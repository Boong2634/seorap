import json
import logging
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from .application import Library, LibraryError, MAX_BUNDLE, MIME, details
from .chatgpt import ChatGPTConnection, ChatGPTError
from .summaries import summarize
from .categories import suggest_category
from .map_examples import seed_examples
from .map_relations import MapRelations, suggest_connections
from .parsers import isolated_extract
from .storage import MAX_FILE, Storage
from .vision import read_image as read_with_chatgpt

LOG = logging.getLogger("seorap")
DIRECTORY = Path(__file__).resolve().parents[1]
DEFAULT_HTML = DIRECTORY.parent / "output" / "seorap-shop-preview.html"
SIGNIN_COOKIE = "seorap_chatgpt_signin"


def worker(library, stop):
    while not stop.is_set():
        try:
            if library.process_next():
                continue
        except Exception:
            LOG.exception("Local archive worker error")
        stop.wait(.35)


async def receive(request, limit):
    if request.headers.get("content-length", "").isdigit() and int(request.headers["content-length"]) > limit:
        raise LibraryError("업로드 크기 한도를 초과했습니다.", 413)
    output = tempfile.SpooledTemporaryFile(max_size=2 * 1024 * 1024)
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise LibraryError("업로드 크기 한도를 초과했습니다.", 413)
            output.write(chunk)
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise


async def payload(request, limit=5_000_000):
    with await receive(request,limit) as contents:
        try:
            data = json.load(contents)
        except (UnicodeDecodeError, ValueError) as error:
            raise LibraryError("JSON 형식을 확인하세요.") from error
        if not isinstance(data, dict):
            raise LibraryError("요청 형식을 확인하세요.")
        return data


def stream_contents(source):
    with source:
        while chunk := source.read(1024 * 1024):
            yield chunk


def create_app(library=None, html=None, start_worker=True, chatgpt=None):
    @asynccontextmanager
    async def lifespan(app):
        storage = library.storage if library is not None else Storage(os.getenv("SEORAP_DATA_DIR", str(DIRECTORY/"data")))
        connection = chatgpt if chatgpt is not None else ChatGPTConnection(storage.directory)
        service = library if library is not None else Library(storage, isolated_extract,
            lambda path: read_with_chatgpt(path, connection),
            category_classifier=lambda item, existing: suggest_category(connection, item, existing),
            summarizer=lambda item: summarize(connection, item))
        if library is None:
            seed_examples(storage)
        service.recover()
        service.cleanup_deleted_files()
        app.state.library = service
        app.state.chatgpt = connection
        app.state.map_relations = MapRelations(storage, lambda anchor, candidates: suggest_connections(connection, anchor, candidates))
        stop = Event()
        background = Thread(target=worker,args=(service,stop),daemon=True) if start_worker else None
        if background:
            background.start()
        try:
            yield
        finally:
            stop.set()
            if background:
                background.join(3)
            if chatgpt is None:
                connection.client.close()

    app = FastAPI(title="서랍", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    frontend = Path(html or os.getenv("SEORAP_HTML", str(DEFAULT_HTML)))

    def service(request: Request):
        return request.app.state.library

    def connection(request: Request):
        return request.app.state.chatgpt

    def map_relations(request: Request):
        return request.app.state.map_relations

    @app.middleware("http")
    async def local_requests(request, call_next):
        if request.url.hostname not in {"localhost","127.0.0.1","::1"}:
            return JSONResponse({"detail":"이 서비스는 로컬 주소에서 사용할 수 있습니다."},403)
        origin = request.headers.get("origin")
        permitted = f"{request.url.scheme}://{request.url.netloc}"
        if (origin and origin != permitted) or (request.url.path.startswith("/api/") and
                                               request.headers.get("sec-fetch-site") == "cross-site"):
            return JSONResponse({"detail":"서랍 화면에서 요청을 다시 시작하세요."},403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ValueError)
    async def bad_request(request, error):
        status = error.status if isinstance(error,(LibraryError,ChatGPTError)) else 400
        return JSONResponse({"detail":str(error)},status)

    @app.exception_handler(OSError)
    async def disk_error(request, error):
        LOG.error("Local storage error: %s", type(error).__name__)
        return JSONResponse({"detail":"로컬 저장 공간과 권한을 확인하세요."},507)

    @app.get("/")
    def page():
        source = frontend.read_text(encoding="utf-8")
        return HTMLResponse(source.replace("<head>",'<head><meta name="seorap-server" content="enabled">',1))

    @app.get("/health")
    def health():
        return {"status":"ok"}

    @app.post("/api/bootstrap")
    async def bootstrap(request: Request, library=Depends(service)):
        raw = await payload(request)
        items = raw.get("items",[])
        if not isinstance(items,list) or len(items) > 20:
            raise LibraryError("예시 자료 목록을 확인하세요.")
        for item in items:
            if not isinstance(item,dict) or item.get("sample") is not True or item.get("blob") or item.get("versions"):
                raise LibraryError("예시 자료 형식을 확인하세요.")
            library.validate_bundle_item(item)
        await run_in_threadpool(library.seed, items)
        return {"ready":True}

    @app.get("/api/library")
    def snapshot(library=Depends(service)):
        return library.snapshot()

    @app.get("/api/search")
    def search(term: list[str] = Query(default=[]), library=Depends(service)):
        return {"ids":library.search([value[:120] for value in term[:64]])}

    @app.get("/api/map/relations/{key}")
    def read_relations(key: str, relations=Depends(map_relations)):
        return relations.get(key)

    @app.post("/api/map/relations/{key}")
    def generate_relations(key: str, relations=Depends(map_relations)):
        return relations.generate(key)

    @app.put("/api/items/{key}")
    async def save(key: str, request: Request, library=Depends(service)):
        change = await payload(request)
        return await run_in_threadpool(library.save_item,key,change)

    @app.delete("/api/items/{key}")
    def delete_item(key: str, library=Depends(service)):
        return library.delete_item(key)

    @app.post("/api/items/{key}/category",status_code=202)
    def classify_item(key: str, library=Depends(service)):
        return library.retry_category(key)

    @app.post("/api/items/{key}/summary",status_code=202)
    def generate_summary(key: str, library=Depends(service)):
        return library.retry_summary(key)

    @app.put("/api/items/{key}/chatgpt-summary")
    async def review(key: str, request: Request, library=Depends(service)):
        raw = await payload(request)
        return await run_in_threadpool(library.save_chatgpt_review,key,raw)

    @app.put("/api/studio")
    async def studio(request: Request, library=Depends(service)):
        data = await payload(request)
        return await run_in_threadpool(library.update_studio,data.get("studio"),data.get("revision"))

    @app.get("/api/studio")
    def studio_state(library=Depends(service)):
        with library.storage.connect() as db:
            return {"studio":library.storage.setting(db,"studio",{"cards":[],"scenes":[]}),
                    "revision":library.storage.setting(db,"studio-revision",0)}

    @app.post("/api/files",status_code=202)
    async def files(request: Request, filename: str, item: str | None = None, library=Depends(service)):
        with await receive(request,MAX_FILE) as source:
            return await run_in_threadpool(library.accept,filename,source,item)

    @app.post("/api/jobs/{key}/retry",status_code=202)
    def retry(key: str, library=Depends(service)):
        return library.retry(key)

    @app.post("/api/import-history/clear")
    async def clear_import_history(request: Request, library=Depends(service)):
        records = (await payload(request)).get("records")
        return await run_in_threadpool(library.clear_import_history,records)

    @app.post("/api/items/{key}/image-text",status_code=202)
    def read_image(key: str, library=Depends(service)):
        return library.read_image(key)

    @app.get("/api/blobs/{sha}")
    def blob(sha: str, filename: str, inline: bool = False, library=Depends(service)):
        path = library.storage.blob_path(sha)
        if not path.is_file():
            raise LibraryError("파일을 찾을 수 없습니다.",404)
        name, fmt, _ = details(filename)
        show = inline and fmt in MIME
        return FileResponse(path,media_type=MIME[fmt] if show else "application/octet-stream",
                            filename=name,content_disposition_type="inline" if show else "attachment",
                            headers={"Content-Security-Policy":"sandbox"})

    @app.get("/api/bundle")
    def export(library=Depends(service)):
        bundle = library.export_bundle()
        return StreamingResponse(stream_contents(bundle),media_type="application/zip",
                                 headers={"Content-Disposition":'attachment; filename="seorap-backup.zip"'})

    @app.post("/api/bundle")
    async def restore(request: Request, library=Depends(service)):
        with await receive(request,MAX_BUNDLE) as bundle:
            return await run_in_threadpool(library.import_bundle,bundle)

    @app.get("/api/usage")
    def usage(chatgpt=Depends(connection)):
        return chatgpt.status()

    @app.post("/api/chatgpt/connect")
    def connect_chatgpt(request: Request, chatgpt=Depends(connection)):
        if request.url.hostname != "127.0.0.1" or request.url.scheme != "http":
            raise LibraryError("http://127.0.0.1:8765에서 서랍을 열고 ChatGPT를 연결하세요.")
        callback = f"http://{request.url.netloc}/auth/callback"
        url, state = chatgpt.start(callback)
        response = JSONResponse({"url":url})
        response.set_cookie(SIGNIN_COOKIE, state, max_age=600, path="/auth/callback", httponly=True, samesite="lax")
        return response

    @app.get("/auth/callback")
    def chatgpt_callback(request: Request, chatgpt=Depends(connection)):
        query = request.query_params
        result = chatgpt.finish(query.get("state"), request.cookies.get(SIGNIN_COOKIE), query.get("code"),
                                query.get("client_id"), query.get("error"))
        response = RedirectResponse(f"/?chatgpt={result}", status_code=303, headers={"Referrer-Policy":"no-referrer"})
        response.delete_cookie(SIGNIN_COOKIE, path="/auth/callback")
        return response

    @app.post("/api/chatgpt/enable")
    async def enable_chatgpt(request: Request, chatgpt=Depends(connection), library=Depends(service)):
        if (await payload(request)).get("includedOnly") is not True:
            raise LibraryError("ChatGPT 설정에서 외부 앱의 크레딧 사용을 끈 상태를 확인하세요.")
        status = await run_in_threadpool(chatgpt.enable)
        await run_in_threadpool(library.retry_blocked_categories)
        return status

    @app.post("/api/chatgpt/disconnect")
    def disconnect_chatgpt(chatgpt=Depends(connection)):
        return {"revoked":chatgpt.disconnect()}

    return app


app = create_app()

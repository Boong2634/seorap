import pytest
from fastapi.testclient import TestClient

from seorap.application import Library
from seorap.storage import Storage
from seorap.web import create_app

HOST = "http://127.0.0.1:8765"


@pytest.fixture
def system(tmp_path):
    library = Library(Storage(tmp_path))
    app = create_app(library,start_worker=False)
    with TestClient(app,base_url=HOST) as client:
        yield client,library


def test_http_local_page_and_cross_origin_protection(system):
    client,_ = system
    assert client.get("/health").json() == {"status":"ok"}
    assert 'name="seorap-server"' in client.get("/").text
    assert client.get("/health", headers={"host":"elsewhere.test"}).status_code == 403
    assert client.put("/api/items/memo",json={"title":"회의"},headers={"origin":"https://elsewhere.test"}).status_code == 403
    assert not client.get("/api/usage").json()["paidApi"]


def test_http_upload_read_exact_bytes_and_summary_version(system):
    client,library = system
    response=client.post("/api/files",params={"filename":"paper.md"},content=b"# Evidence\n\nBrand facts")
    assert response.status_code == 202
    assert library.process_next()
    item=client.get("/api/library").json()["items"][0]
    assert client.get("/api/search",params={"term":"Brand"}).json()["ids"] == [item["id"]]
    raw=client.get("/api/blobs/"+item["blob"]["sha"],params={"filename":"paper.md"})
    assert raw.content == b"# Evidence\n\nBrand facts" and "attachment" in raw.headers["content-disposition"]
    url="/api/items/"+item["id"]+"/chatgpt-summary"
    draft={"summary":"검증 요약","sources":["Evidence"],"sourceToken":item["sourceToken"]}
    assert client.put(url,json={**draft,"sources":["invented"]}).status_code == 400
    saved=client.put(url,json=draft).json()
    assert saved["chatgptSummary"]["summary"] == "검증 요약"
    assert client.get("/api/search",params={"term":"검증 요약"}).json()["ids"] == [item["id"]]
    client.post("/api/files",params={"filename":"new.md","item":item["id"]},content=b"# Updated\n\nA new source")
    library.process_next()
    assert client.put(url,json=draft).status_code == 409
    assert client.get("/api/search",params={"term":"검증 요약"}).json()["ids"] == []


def test_worker_recovers_interrupted_record(system):
    client,library = system
    job=client.post("/api/files",params={"filename":"source.txt"},content=b"recover me").json()
    with library.storage.connect(write=True) as db:
        job.update(status="working",stage="read",attempts=1)
        library.storage.put_job(db,job)
    library.recover()
    assert library.process_next()
    finished=client.get("/api/library").json()["jobs"][0]
    assert finished["status"] == "ready" and finished["attempts"] == 2

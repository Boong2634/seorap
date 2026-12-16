import copy
import json
import re
import tempfile
import time
import uuid
import zipfile
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .parsers import IMAGE_FORMATS, MAX_SECTION, MAX_SEGMENTS, ImageRecognitionUnavailable, extract, parse_text
from .storage import MAX_FILE, normalize, verified_id
from .categories import category_id, classified, clean_name, content_token, groups, schedule

FORMATS = {"doc", "image", "link", "memo"}
EMPTY_STUDIO = {"cards": [], "scenes": []}
MAX_BUNDLE = 512 * 1024 * 1024
MIME = dict(zip(
    ("PDF","PNG","JPG","JPEG","WEBP","GIF","BMP","AVIF"),
    ("application/pdf","image/png","image/jpeg","image/jpeg","image/webp","image/gif","image/bmp","image/avif"),
))


class LibraryError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def clock():
    return int(time.time() * 1000)


def safe_url(raw):
    if not isinstance(raw, str):
        return None
    parsed = urlsplit(raw.strip())
    return raw.strip()[:3000] if parsed.scheme in {"http", "https"} and parsed.hostname else None


def details(filename):
    name = str(filename).replace("\\", "/").split("/")[-1].strip()[:240]
    if not name or name in {".", ".."}:
        raise LibraryError("파일 이름을 확인하세요.")
    fmt = name.rsplit(".", 1)[-1].upper()[:20] if "." in name else "FILE"
    fmt = "MD" if fmt == "MARKDOWN" else fmt
    kind = "image" if fmt in IMAGE_FORMATS else "memo" if fmt in {"TXT", "MD"} else "doc"
    return name, fmt, kind


def empty_item(key, title, filename, fmt, kind):
    return {"id":key,"title":title,"filename":filename,"type":kind,"format":fmt,
            "topic":"unknown","tags":[],"segments":[],"created":clock(),"versions":[],
            "note":"","summaryText":"","status":"ready","reason":""}


def clean_segments(raw):
    if not isinstance(raw, list):
        raise LibraryError("본문 구간 형식을 확인하세요.")
    result = []
    for part in raw[:MAX_SEGMENTS]:
        if not isinstance(part, dict) or not part.get("text"):
            continue
        cleaned = {"location": str(part.get("location", "본문"))[:250], "text": str(part["text"])[:MAX_SECTION]}
        box = part.get("imageBox")
        if isinstance(box, list) and len(box) == 4 and all(type(edge) in (int, float) and 0 <= edge <= 1 for edge in box):
            left, top, right, bottom = box
            if left < right and top < bottom:
                cleaned["imageBox"] = box
        result.append(cleaned)
    return result


def clean_studio(value):
    if not isinstance(value, dict):
        raise LibraryError("작업대 형식을 확인하세요.")
    result = {}
    for name in ("cards", "scenes"):
        entries = value.get(name, [])
        if not isinstance(entries, list) or len(entries) > 5000 or not all(
            isinstance(entry, dict) and isinstance(entry.get("id"), str) for entry in entries
        ):
            raise LibraryError("작업대 또는 발표 장면 형식을 확인하세요.")
        result[name] = entries
    return result


def referenced_files(items):
    for item in items:
        for version in [item, *item.get("versions", [])]:
            if version.get("blob"):
                yield version["blob"]


def detach_studio_sources(studio, deleted_ids):
    updated = copy.deepcopy(studio)
    for card in updated["cards"]:
        if card.get("itemId") in deleted_ids:
            card.pop("itemId")
            card["sourceDeleted"] = True
    for scene in updated["scenes"]:
        if scene.get("frame", {}).get("item") in deleted_ids:
            scene["frame"]["item"] = None
            if scene.get("target", "").startswith("item:"):
                scene["target"] = ""
    return updated


class Library:
    def __init__(self, storage, parser=extract, image_parser=None, category_classifier=None, summarizer=None):
        self.storage = storage
        self.parser = parser
        self.image_parser = image_parser
        self.category_classifier = category_classifier
        self.summarizer = summarizer

    def snapshot(self):
        with self.storage.connect() as db:
            items = self.storage.items(db)
            return {"items":items, "categories":groups(items), "jobs": self.storage.jobs(db),
                    "studio": self.storage.setting(db,"studio",EMPTY_STUDIO),
                    "revision": self.storage.setting(db,"studio-revision",0)}

    def search(self, terms):
        with self.storage.connect() as db:
            return self.storage.search(db, terms)

    def seed(self, items):
        with self.storage.connect(write=True) as db:
            if self.storage.setting(db, "seed-initialized", False):
                return
            for item in items:
                if not self.storage.item(db, item["id"]) and not db.execute("SELECT 1 FROM deleted_item WHERE id=?",(item["id"],)).fetchone():
                    if not classified(item):
                        schedule(item)
                    self.storage.put_item(db, item)
            self.storage.put_setting(db, "seed-initialized", True)

    def item(self, key):
        with self.storage.connect() as db:
            item = self.storage.item(db, verified_id(key))
        if not item:
            raise LibraryError("자료를 찾을 수 없습니다.", 404)
        return item

    def save_item(self, key, change):
        verified_id(key)
        if not isinstance(change, dict):
            raise LibraryError("자료 형식을 확인하세요.")
        with self.storage.connect(write=True) as db:
            if db.execute("SELECT 1 FROM deleted_item WHERE id=?",(key,)).fetchone():
                raise LibraryError("삭제한 자료입니다. 새 자료로 추가하세요.",404)
            old = self.storage.item(db, key)
            kind = old["type"] if old else change.get("type", "memo")
            if not old and kind not in {"memo", "link"}:
                raise LibraryError("원본 파일은 파일 추가로 저장하세요.")
            fmt = old["format"] if old else ("URL" if kind == "link" else "MD" if change.get("format") == "MD" else "TXT")
            title = str(change.get("title", old["title"] if old else "")).strip()[:180]
            if not title:
                raise LibraryError("자료 제목을 입력하세요.")
            link = safe_url(change.get("url", old.get("url") if old else None)) if kind == "link" else None
            if kind == "link" and not link:
                raise LibraryError("http 또는 https 주소를 입력하세요.")
            filename = link or f"{title}.{fmt.lower()}"
            item = dict(old) if old else empty_item(key, title, filename, fmt, kind)
            item["title"] = title
            if kind == "link":
                item.update(url=link, filename=link)
            for field in ("note", "summaryText"):
                if field in change:
                    item[field] = str(change[field] or "")[:90000]
            if kind in {"memo", "link"} and not item.get("blob") and "bodyText" in change:
                body = str(change["bodyText"] or "")[:90000]
                item["bodyText"] = body
                item["segments"] = parse_text(body, fmt)
                item["status"] = "ready" if item["segments"] else "partial"
                item["reason"] = "" if item["segments"] else "저장한 본문이 없습니다."
            if not old or content_token(old) != content_token(item):
                schedule(item)
                self.schedule_summary(item)
            if "categoryName" in change:
                if change["categoryName"]:
                    name = clean_name(change["categoryName"])
                    item.update(topic=category_id(name),topicName=name,categoryState="manual",categoryReason="")
                else:
                    schedule(item, force=True)
            if isinstance(change.get("tags"), list):
                item["tags"] = list(dict.fromkeys(str(tag).strip()[:80] for tag in change["tags"] if str(tag).strip()))[:12]
            if old:
                item["modified"] = clock()
            self.storage.put_item(db, item)
            return item

    def delete_item(self, key):
        verified_id(key)
        with self.storage.connect(write=True) as db:
            item = self.storage.item(db,key)
            if item:
                jobs = [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM job WHERE item_id=?",(key,))]
                blobs = {blob["sha"] for blob in referenced_files([item,*jobs])}
                db.executemany("INSERT OR IGNORE INTO pending_blob_delete VALUES(?)",[(sha,) for sha in blobs])
                db.execute("DELETE FROM search WHERE id=?",(key,))
                db.execute("DELETE FROM job WHERE item_id=?",(key,))
                db.execute("DELETE FROM item WHERE id=?",(key,))
                db.execute("INSERT OR IGNORE INTO deleted_item VALUES(?)",(key,))
                db.execute("""DELETE FROM settings WHERE key=? OR (key LIKE 'map-relations:%' AND EXISTS(
                    SELECT 1 FROM json_each(settings.value,'$.connections')
                    WHERE json_extract(json_each.value,'$.targetId')=?))""",("map-relations:"+key,key))
                previous = self.storage.setting(db,"studio",EMPTY_STUDIO)
                updated = detach_studio_sources(previous,{key})
                if updated != previous:
                    self.storage.put_setting(db,"studio",updated)
                    self.storage.put_setting(db,"studio-revision",self.storage.setting(db,"studio-revision",0)+1)
        self.cleanup_deleted_files()
        return {"deleted":key}

    def cleanup_deleted_files(self):
        with self.storage.connect(write=True) as db:
            pending = [row["sha"] for row in db.execute("SELECT sha FROM pending_blob_delete")]
            if not pending:
                return
            referenced = {blob["sha"] for blob in referenced_files([*self.storage.items(db),*self.storage.jobs(db)])}
            for sha in pending:
                try:
                    if sha not in referenced:
                        self.storage.blob_path(sha).unlink(missing_ok=True)
                except OSError:
                    continue
                db.execute("DELETE FROM pending_blob_delete WHERE sha=?",(sha,))

    def update_studio(self, value, revision):
        value = clean_studio(value)
        with self.storage.connect(write=True) as db:
            saved = self.storage.setting(db, "studio-revision", 0)
            if revision != saved:
                raise LibraryError("작업대가 다른 창에서 변경되었습니다. 새로 읽어 주세요.", 409)
            deleted_ids = {row["id"] for row in db.execute("SELECT id FROM deleted_item")}
            if deleted_ids:
                value = detach_studio_sources(value,deleted_ids)
            self.storage.put_setting(db, "studio", value)
            self.storage.put_setting(db, "studio-revision", saved + 1)
            return {"studio":value,"revision":saved+1}

    def save_chatgpt_review(self, key, review):
        with self.storage.connect(write=True) as db:
            item = self.storage.item(db,verified_id(key))
            if not item:
                raise LibraryError("자료를 찾을 수 없습니다.",404)
            if not item.get("sourceToken") or review.get("sourceToken") != item["sourceToken"]:
                raise LibraryError("원본이 변경되었습니다. 현재 원본에서 요청을 다시 복사하세요.",409)
            summary = review.get("summary")
            sources = review.get("sources")
            available = {part["location"] for part in item["segments"]}
            if not isinstance(summary,str) or not summary.strip() or len(summary)>12000:
                raise LibraryError("요약은 12,000자 이하로 입력하세요.")
            if not isinstance(sources,list) or not sources or len(sources)>16 or not all(
                isinstance(source,str) and source in available for source in sources
            ):
                raise LibraryError("원본에 있는 출처 위치를 하나 이상 입력하세요.")
            tags = review.get("tags",[])
            item["chatgptSummary"] = {"summary":summary.strip(),"sources":list(dict.fromkeys(sources)),
                                      "tags":[str(tag)[:80] for tag in tags[:12]] if isinstance(tags,list) else [],
                                      "sourceToken":item["sourceToken"],"created":clock()}
            self.storage.put_item(db,item)
            return item

    def accept(self, filename, stream, item_id=None):
        filename, fmt, kind = details(filename)
        if item_id is not None:
            verified_id(item_id)
        with self.storage.connect(write=True) as db:
            if item_id:
                item = self.storage.item(db, item_id)
                if not item:
                    raise LibraryError("자료를 찾을 수 없습니다.", 404)
                if db.execute("SELECT 1 FROM job WHERE item_id=? AND status IN ('queued','working')", (item_id,)).fetchone():
                    raise LibraryError("이 자료를 처리 중입니다.", 409)
            blob = self.storage.store_blob(stream)
            blob["type"] = MIME.get(fmt, "application/octet-stream")
            if not item_id:
                result = db.execute("""SELECT id FROM item WHERE json_extract(payload,'$.blob.sha')=? LIMIT 1""",
                                    (blob["sha"],)).fetchone()
                if result:
                    job = {"id":uuid.uuid4().hex,"itemId":result["id"],"filename":filename,"format":fmt,
                           "status":"duplicate","reason":"같은 파일이 이미 있습니다.","created":clock()}
                    self.storage.put_job(db, job)
                    return job
                item = empty_item(uuid.uuid4().hex,PurePosixPath(filename).stem,filename,fmt,kind)
                item.update(blob=blob,status="working",reason="원본을 저장했습니다.")
                self.storage.put_item(db, item)
            return self.queue_file(db, item["id"], filename, fmt, kind, blob, replacement=bool(item_id))

    def queue_file(self, db, item_id, filename, fmt, kind, blob, *, replacement, reprocess=False):
        job = {"id":uuid.uuid4().hex,"itemId":item_id,"filename":filename,"format":fmt,
               "type":kind,"blob":blob,"replacement":replacement,"status":"queued","stage":"save",
               "created":clock(),"attempts":0,"reason":""}
        if reprocess:
            job["reprocess"] = True
        self.storage.put_job(db, job)
        return job

    def read_image(self, item_id):
        with self.storage.connect(write=True) as db:
            item = self.storage.item(db, verified_id(item_id))
            if not item:
                raise LibraryError("자료를 찾을 수 없습니다.", 404)
            blob = item.get("blob")
            if item["format"] not in IMAGE_FORMATS or not blob:
                raise LibraryError("이미지 원본이 있는 자료만 글자를 읽을 수 있습니다.")
            active = db.execute("SELECT payload FROM job WHERE item_id=? AND status IN ('queued','working')",
                                (item_id,)).fetchone()
            if active:
                job = json.loads(active["payload"])
                if not job["replacement"] and job["blob"]["sha"] == blob["sha"]:
                    return job
                raise LibraryError("이 자료를 처리 중입니다.", 409)
            if item["segments"] and item.get("imageTextProvider") == "chatgpt":
                raise LibraryError("저장된 이미지 글자를 원문에서 확인할 수 있습니다.", 409)
            return self.queue_file(db, item_id, item["filename"], item["format"], "image", blob,
                                   replacement=False, reprocess=True)

    def retry(self, job_id):
        with self.storage.connect(write=True) as db:
            job = self.storage.job(db, verified_id(job_id))
            if not job:
                raise LibraryError("처리 기록을 찾을 수 없습니다.", 404)
            if job["status"] in {"queued","working"}:
                return job
            latest = db.execute("SELECT id FROM job WHERE item_id=? AND status!='duplicate' ORDER BY created DESC, rowid DESC LIMIT 1",
                                (job["itemId"],)).fetchone()
            if job["status"] not in {"failed", "partial"} or latest["id"] != job_id:
                raise LibraryError("현재 파일의 실패 기록만 다시 시도할 수 있습니다.", 409)
            job.update(status="queued",stage="save",reason="")
            job.pop("historyHidden",None)
            self.storage.put_job(db, job)
            return job

    def clear_import_history(self, records):
        if not isinstance(records,list) or not 1 <= len(records) <= 10000:
            raise LibraryError("지울 처리 내역을 선택하세요.")
        cleared = 0
        with self.storage.connect(write=True) as db:
            for record in records:
                if not isinstance(record,dict) or record.get("kind") not in {"job","item"}:
                    raise LibraryError("처리 내역 형식을 확인하세요.")
                key = verified_id(record.get("id"))
                if record["kind"] == "job":
                    entry = self.storage.job(db,key)
                else:
                    entry = self.storage.item(db,key)
                if entry is None:
                    continue
                active = entry["status"] in {"queued","working"}
                if record["kind"] == "item":
                    active = active or db.execute("SELECT 1 FROM job WHERE item_id=? AND status IN ('queued','working')",
                                                  (key,)).fetchone() is not None
                if active:
                    raise LibraryError("진행 중인 내역은 처리가 끝난 뒤 지울 수 있습니다.",409)
                if entry.get("historyHidden"):
                    continue
                entry["historyHidden"] = True
                if record["kind"] == "job":
                    self.storage.put_job(db,entry)
                else:
                    self.storage.put_item(db,entry)
                cleared += 1
        return {"cleared":cleared}

    def recover(self):
        with self.storage.connect(write=True) as db:
            for job in self.storage.jobs(db):
                if job["status"] == "working":
                    job.update(status="queued", stage="save")
                    self.storage.put_job(db, job)
            for item in self.storage.items(db):
                if item.get("summaryState") == "working":
                    self.schedule_summary(item)
                    self.storage.put_item(db,item)
                if not classified(item) and item.get("categoryState") not in {"pending","blocked"}:
                    schedule(item, force=True)
                    self.storage.put_item(db,item)
                elif item.get("categoryState") == "working":
                    item["categoryState"] = "pending"
                    self.storage.put_item(db,item)

    def retry_category(self, key):
        with self.storage.connect(write=True) as db:
            item = self.storage.item(db, verified_id(key))
            if not item:
                raise LibraryError("자료를 찾을 수 없습니다.",404)
            schedule(item, force=True)
            self.storage.put_item(db,item)
        return item

    def retry_blocked_categories(self):
        with self.storage.connect(write=True) as db:
            for item in self.storage.items(db):
                if item.get("summaryState") == "blocked":
                    self.schedule_summary(item)
                    self.storage.put_item(db,item)
                if item.get("categoryState") == "blocked":
                    schedule(item, force=True)
                    self.storage.put_item(db,item)

    @staticmethod
    def schedule_summary(item):
        item["summaryState"] = "pending" if item.get("segments") else "empty"
        item.pop("summaryReason", None)

    def retry_summary(self, key):
        with self.storage.connect(write=True) as db:
            item = self.storage.item(db, verified_id(key))
            if not item:
                raise LibraryError("자료를 찾을 수 없습니다.", 404)
            if not item.get("segments"):
                raise LibraryError("요약할 본문이 없습니다.")
            if item.get("summaryState") not in {"working", "pending"}:
                self.schedule_summary(item)
                self.storage.put_item(db, item)
            return item

    def process_summary(self):
        with self.storage.connect(write=True) as db:
            row = db.execute("SELECT payload FROM item WHERE json_extract(payload,'$.summaryState')='pending' "
                             "ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return False
            item = json.loads(row["payload"])
            item["summaryState"] = "working"
            self.storage.put_item(db, item)
        try:
            if not self.summarizer:
                raise ValueError("ChatGPT 구독 연결을 확인하세요.")
            result = self.summarizer(item)
            reason = ""
        except Exception as error:
            result = None
            reason = str(error)[:240] if isinstance(error, ValueError) else "ChatGPT 요약에 실패했습니다. 다시 시도하세요."
        with self.storage.connect(write=True) as db:
            current = self.storage.item(db, item["id"])
            if current and current.get("summaryState") == "working" and current["sourceToken"] == item["sourceToken"]:
                if result:
                    current["chatgptSummary"] = {**result, "sourceToken": item["sourceToken"], "created": clock()}
                current.update(summaryState="ready" if result else "blocked", summaryReason=reason)
                self.storage.put_item(db, current)
        return True

    def process_category(self):
        with self.storage.connect(write=True) as db:
            row = db.execute("SELECT payload FROM item WHERE json_extract(payload,'$.categoryState')='pending' "
                             "AND json_extract(payload,'$.status')!='working' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return False
            item = json.loads(row["payload"])
            item["categoryState"] = "working"
            self.storage.put_item(db,item)
            existing = [entry for entry in groups(self.storage.items(db)) if entry["id"] != "unknown"]
        token = content_token(item)
        try:
            if not item.get("segments") and item["type"] not in {"memo","link"}:
                raise ValueError("본문을 읽은 뒤 자동 분류할 수 있습니다.")
            if self.category_classifier is None:
                raise ValueError("ChatGPT 구독을 연결하면 자료를 자동 분류합니다.")
            result = self.category_classifier(item, existing)
            name = clean_name(result.get("name"))
            if name == "미분류":
                raise ValueError("분류할 근거가 부족합니다. 내용을 추가한 뒤 다시 시도하세요.")
            tags = result.get("tags",[])
            if not isinstance(tags,list):
                raise ValueError("분류 태그 형식을 확인하세요.")
            reason = ""
        except Exception as error:
            name, tags = None, []
            reason = str(error)[:250] if isinstance(error,ValueError) else "자동 분류에 실패했습니다. 다시 시도하세요."
        with self.storage.connect(write=True) as db:
            current = self.storage.item(db,item["id"])
            if current is None or current.get("categoryState") != "working" or content_token(current) != token:
                return True
            if name:
                key = category_id(name)
                peer = next((other for other in self.storage.items(db) if other.get("topic") == key and classified(other)), None)
                current.update(topic=key,topicName=peer["topicName"] if peer else name,categoryState="ready",categoryReason="")
                current["tags"] = list(dict.fromkeys([*current.get("tags",[]),*(str(tag).strip()[:80] for tag in tags if isinstance(tag,str) and tag.strip())]))[:12]
            else:
                current.update(topic="unknown",topicName="미분류",categoryState="blocked",categoryReason=reason)
            current["categoryToken"] = token
            self.storage.put_item(db,current)
        return True

    def process_next(self):
        with self.storage.connect(write=True) as db:
            row = db.execute("SELECT payload FROM job WHERE status='queued' ORDER BY created, rowid LIMIT 1").fetchone()
            if row is not None:
                job = json.loads(row["payload"])
                job.update(status="working",stage="read",attempts=job["attempts"]+1)
                self.storage.put_job(db, job)
        if row is None:
            return self.process_category() or self.process_summary()
        is_image = job["format"] in IMAGE_FORMATS
        try:
            path = self.storage.blob_path(job["blob"]["sha"])
            if is_image and self.image_parser is None:
                raise ImageRecognitionUnavailable("ChatGPT 구독을 연결하면 이미지의 글자를 읽을 수 있습니다.")
            segments = clean_segments(self.image_parser(path) if is_image else self.parser(path, job["format"]))
            status = "ready" if segments else "partial"
            if segments:
                cause = ""
            elif job["format"] in IMAGE_FORMATS:
                cause = "원본을 보관했습니다. 이미지에서 검색할 수 있는 글자를 찾지 못했습니다."
            else:
                cause = "원본을 보관했습니다. 검색할 수 있는 본문은 없습니다."
            with self.storage.connect(write=True) as db:
                if not self.storage.job(db,job["id"]):
                    return True
                job["stage"] = "index"
                self.storage.put_job(db, job)
        except ImageRecognitionUnavailable as error:
            segments, status, cause = [], "partial", str(error)
        except Exception as error:
            segments, status = [], "failed"
            cause = str(error)[:240] if isinstance(error, ValueError) else "본문을 읽지 못했습니다. 다시 시도하거나 파일을 교체하세요."
        with self.storage.connect(write=True) as db:
            if not self.storage.job(db,job["id"]):
                return True
            current = self.storage.item(db, job["itemId"])
            retain_text = current and job.get("reprocess") and current["segments"] and status != "ready"
            if retain_text:
                current.update(processedAt=clock(), attempts=job["attempts"], reason=cause)
                self.storage.put_item(db, current)
            elif current and (not job["replacement"] or status != "failed"):
                versions = current.get("versions", [])
                if job["replacement"] and current.get("blob") and current["blob"]["sha"] != job["blob"]["sha"]:
                    versions = [{"filename":current["filename"],"blob":current["blob"]}, *versions]
                current.update(filename=job["filename"],format=job["format"],type=job["type"],blob=job["blob"],
                               versions=versions,segments=segments,status=status,
                               attempts=job["attempts"],processedAt=clock(),reason=cause)
                schedule(current)
                self.schedule_summary(current)
                current.pop("imageTextProvider", None)
                if is_image and status == "ready":
                    current["imageTextProvider"] = "chatgpt"
                current.pop("missingOriginal", None)
                self.storage.put_item(db, current)
            job.update(status=status,reason=cause,processedAt=clock())
            self.storage.put_job(db, job)
        return True

    def export_bundle(self):
        output = tempfile.TemporaryFile()
        try:
            with self.storage.connect(write=True) as db, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
                manifest = {"schema":1,"items":self.storage.items(db),"studio":self.storage.setting(db,"studio",EMPTY_STUDIO),
                            "jobs":self.storage.jobs(db)}
                archive.writestr("manifest.json",json.dumps(manifest,ensure_ascii=False))
                blobs = {blob["sha"]:blob for blob in referenced_files([*manifest["items"],*manifest["jobs"]])}
                for sha in blobs:
                    archive.write(self.storage.blob_path(sha), "blobs/"+sha)
            output.seek(0)
            return output
        except BaseException:
            output.close()
            raise

    def import_bundle(self, stream):
        try:
            with self.storage.connect(write=True) as db, zipfile.ZipFile(stream) as archive:
                entries = archive.infolist()
                if len(entries) > 16000 or sum(entry.file_size for entry in entries) > MAX_BUNDLE:
                    raise LibraryError("묶음의 압축 해제 한도를 초과했습니다.")
                if archive.getinfo("manifest.json").file_size > 80 * 1024 * 1024:
                    raise LibraryError("자료 목록이 너무 큽니다.")
                manifest = json.loads(archive.read("manifest.json"))
                items = manifest.get("items")
                if manifest.get("schema") != 1 or not isinstance(items, list) or len(items) > 5000:
                    raise LibraryError("지원하지 않는 백업 묶음입니다.")
                studio = clean_studio(manifest.get("studio", EMPTY_STUDIO))
                jobs = manifest.get("jobs", [])
                if not isinstance(jobs, list) or len(jobs) > 10000 or not all(isinstance(job,dict) for job in jobs):
                    raise LibraryError("처리 기록 형식을 확인하세요.")
                for item in items:
                    self.validate_bundle_item(item)
                expected = {blob["sha"]:int(blob["size"]) for blob in referenced_files([*items,*jobs])}
                for sha, size in expected.items():
                    self.storage.blob_path(sha)
                    path = "blobs/"+sha
                    if not 0 <= size <= MAX_FILE or archive.getinfo(path).file_size != size:
                        raise LibraryError("원본 파일 크기가 맞지 않습니다.")
                    with archive.open(path) as source:
                        self.storage.store_blob(source, expected=sha)
                imported = set()
                for item in items:
                    current = self.storage.item(db,item["id"])
                    edited_sample = current and current.get("sample") and item.get("sample") and (
                        not current.get("modified") and not current.get("note") and not current.get("summaryText") and
                        not current.get("chatgptSummary") and (item.get("modified") or item.get("summaryText") or item.get("note"))
                    )
                    if not current or edited_sample:
                        db.execute("DELETE FROM deleted_item WHERE id=?",(item["id"],))
                        self.storage.put_item(db, item)
                        imported.add(item["id"])
                for job in jobs:
                    if not job.get("blob") or verified_id(job["itemId"]) not in imported:
                        continue
                    if not self.storage.job(db, verified_id(job["id"])):
                        if job["status"] == "working":
                            job.update(status="queued",stage="save")
                        self.storage.put_job(db,job)
                previous = self.storage.setting(db,"studio",EMPTY_STUDIO)
                merged = {kind: [*previous[kind], *(entry for entry in studio[kind]
                           if not any(prior["id"]==entry["id"] for prior in previous[kind]))] for kind in previous}
                if merged != previous:
                    self.storage.put_setting(db,"studio",merged)
                    self.storage.put_setting(db,"studio-revision",self.storage.setting(db,"studio-revision",0)+1)
        except (AttributeError, KeyError, TypeError, OSError, zipfile.BadZipFile, ValueError) as error:
            if isinstance(error, LibraryError):
                raise
            if "체크섬" in str(error):
                raise LibraryError(str(error)) from error
            raise LibraryError("묶음 형식 또는 원본 파일을 확인하세요.") from error
        return {"items":len(imported)}

    @staticmethod
    def validate_bundle_item(item):
        verified_id(item["id"])
        if not isinstance(item.get("title"), str) or not isinstance(item.get("filename"), str):
            raise LibraryError("자료 제목과 파일 이름을 확인하세요.")
        if item.get("type","doc") not in FORMATS:
            raise LibraryError("자료 형식을 확인하세요.")
        item.setdefault("type","doc")
        item.setdefault("format","FILE")
        item.setdefault("created",clock())
        item.setdefault("note","")
        item.setdefault("summaryText","")
        item.setdefault("reason","")
        item.setdefault("status","ready")
        if item["status"] not in {"working","ready","partial","failed"}:
            raise LibraryError("자료 상태를 확인하세요.")
        for key in ("format","note","summaryText","reason"):
            item[key] = str(item[key] or "")
        if not isinstance(item["created"],(int,float)):
            item["created"] = clock()
        item["segments"] = clean_segments(item.get("segments",[]))
        if classified(item):
            item["topicName"] = clean_name(item["topicName"])
            if item.get("categoryState") not in {"ready","manual"}:
                item["categoryState"] = "ready"
        else:
            schedule(item, force=True)
        item["tags"] = [str(tag)[:80] for tag in item.get("tags",[])][:12]
        item["url"] = safe_url(item.get("url"))
        item.setdefault("versions",[])
        result = item.get("chatgptSummary")
        if result is not None and (not isinstance(result,dict) or not isinstance(result.get("summary"),str)
                                   or not isinstance(result.get("sources"),list)
                                   or not isinstance(result.get("tags",[]),list)):
            raise LibraryError("ChatGPT 요약 형식을 확인하세요.")

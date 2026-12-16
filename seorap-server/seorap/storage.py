import hashlib
import json
import os
import re
import sqlite3
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path

MAX_FILE = 40 * 1024 * 1024


def normalize(text):
    value = unicodedata.normalize("NFKC", str(text)).casefold()
    return re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", value)


def verified_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,180}", value):
        raise ValueError("잘못된 자료 식별자입니다.")
    return value


class Storage:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.blobs = self.directory / "blobs"
        self.blobs.mkdir(exist_ok=True)
        self.database = self.directory / "library.sqlite3"
        db = sqlite3.connect(self.database, timeout=15)
        try:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS item(id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS job(
                    id TEXT PRIMARY KEY, item_id TEXT NOT NULL, status TEXT NOT NULL,
                    created INTEGER NOT NULL, payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS job_order ON job(status, created);
                CREATE INDEX IF NOT EXISTS job_item ON job(item_id, created);
                CREATE TABLE IF NOT EXISTS deleted_item(id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS pending_blob_delete(sha TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(id UNINDEXED, content, tokenize='trigram');
            """)
        finally:
            db.close()

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.database, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def blob_path(self, sha):
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise ValueError("잘못된 원본 식별자입니다.")
        return self.blobs / sha

    def store_blob(self, stream, expected=None):
        digest, size = hashlib.sha256(), 0
        fd, name = tempfile.mkstemp(prefix=".incoming-", dir=self.blobs)
        path = Path(name)
        try:
            with os.fdopen(fd, "wb") as output:
                while chunk := stream.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_FILE:
                        raise ValueError("40 MiB 이하의 파일을 선택하세요.")
                    output.write(chunk)
                    digest.update(chunk)
                output.flush()
                os.fsync(output.fileno())
            sha = digest.hexdigest()
            if expected is not None and expected != sha:
                raise ValueError("원본 체크섬이 일치하지 않습니다.")
            destination = self.blob_path(sha)
            if not destination.exists():
                try:
                    os.replace(path, destination)
                except PermissionError:
                    if not destination.is_file():
                        raise
            return {"sha": sha, "size": size}
        finally:
            path.unlink(missing_ok=True)

    def item(self, db, key):
        row = db.execute("SELECT payload FROM item WHERE id=?", (key,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def items(self, db):
        return [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM item")]

    def put_item(self, db, item):
        key = item["id"]
        source = (item.get("blob") or {}).get("sha") or json.dumps(item.get("segments",[]),ensure_ascii=False)
        if item.get("imageTextProvider") == "chatgpt":
            source += json.dumps(item.get("segments", []), ensure_ascii=False, sort_keys=True)
        item["sourceToken"] = hashlib.sha256(source.encode()).hexdigest()
        db.execute("INSERT OR REPLACE INTO item VALUES(?,?)", (key, json.dumps(item, ensure_ascii=False)))
        fields = [item.get(key, "") for key in ("title", "filename", "note", "summaryText", "topic")]
        analysis = item.get("chatgptSummary")
        if isinstance(analysis,dict) and analysis.get("sourceToken") == item["sourceToken"]:
            fields.append(str(analysis.get("summary","")))
        fields.append(item.get("topicName", ""))
        fields.extend(item.get("tags", []))
        for part in item.get("segments", []):
            fields.append(part["text"])
            if item.get("type") == "image":
                compact = "".join(part["text"].split())
                if compact != part["text"]:
                    fields.append(compact)
        db.execute("DELETE FROM search WHERE id=?", (key,))
        db.execute("INSERT INTO search VALUES(?,?)", (key, normalize(" ".join(fields))))

    def search(self, db, terms):
        normalized = list(dict.fromkeys(normalize(term).strip() for term in terms if term.strip()))[:64]
        long = [word for word in normalized if len(word) >= 3]
        short = [word for word in normalized if len(word) < 3]
        result = set()
        if long:
            query = " OR ".join('"' + word.replace('"', '""') + '"' for word in long)
            result.update(row["id"] for row in db.execute("SELECT id FROM search WHERE search MATCH ?", (query,)))
        if short:
            where = " OR ".join("instr(content, ?) > 0" for _ in short)
            result.update(row["id"] for row in db.execute(f"SELECT id FROM search WHERE {where}", short))
        return sorted(result) if normalized else [row["id"] for row in db.execute("SELECT id FROM item")]

    def job(self, db, key):
        row = db.execute("SELECT payload FROM job WHERE id=?", (key,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def jobs(self, db):
        return [json.loads(row["payload"]) for row in db.execute("SELECT payload FROM job ORDER BY created DESC, rowid DESC")]

    def put_job(self, db, job):
        db.execute("INSERT INTO job VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET status=excluded.status,payload=excluded.payload",
                   (job["id"], job["itemId"], job["status"], job["created"], json.dumps(job, ensure_ascii=False)))

    def setting(self, db, key, default):
        row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def put_setting(self, db, key, value):
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value, ensure_ascii=False)))

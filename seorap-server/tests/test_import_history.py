import io

from fastapi.testclient import TestClient

from seorap.application import Library
from seorap.storage import Storage
from seorap.web import create_app

HOST = "http://127.0.0.1:8765"


def test_clearing_history_retains_documents_search_and_retry(tmp_path):
    library = Library(Storage(tmp_path))
    job = library.accept("source.txt",io.BytesIO(b"archived searchable source"))
    library.process_next()
    original = library.item(job["itemId"])
    duplicate = library.accept("copy.txt",io.BytesIO(b"archived searchable source"))
    library.save_item("memo",{"title":"My memo","bodyText":"persistent memo"})
    memo = library.item("memo")
    broken = library.accept("broken.pdf",io.BytesIO(b"bad pdf"))
    library.process_next()
    records = [{"kind":"job","id":entry["id"]} for entry in (job,duplicate,broken)]
    records.append({"kind":"item","id":"memo"})
    with TestClient(create_app(library,start_worker=False),base_url=HOST) as client:
        endpoint = "/api/import-history/clear"
        assert client.post(endpoint,json={"records":records},headers={"origin":"https://elsewhere.test"}).status_code == 403
        assert client.post(endpoint,json={"records":records}).json() == {"cleared":4}
        assert client.post(endpoint,json={"records":records}).json() == {"cleared":0}
        assert library.item(original["id"]) == original
        assert library.item("memo") == {**memo,"historyHidden":True}
        assert library.search(["searchable"]) == [original["id"]]
        raw = client.get(f"/api/blobs/{original['blob']['sha']}",params={"filename":"source.txt"})
        assert raw.content == b"archived searchable source"
        assert client.post(f"/api/jobs/{broken['id']}/retry").status_code == 202
        with library.storage.connect() as db:
            assert not library.storage.job(db,broken["id"]).get("historyHidden")
    restarted = Library(Storage(tmp_path))
    with restarted.storage.connect() as db:
        assert restarted.storage.job(db,job["id"])["historyHidden"] is True
    assert restarted.item("memo")["historyHidden"] is True
    replacement = restarted.accept("new.txt",io.BytesIO(b"new version"),original["id"])
    assert not replacement.get("historyHidden")


def test_active_history_cannot_be_cleared_and_bulk_failure_is_atomic(tmp_path):
    library = Library(Storage(tmp_path))
    done = library.accept("done.txt",io.BytesIO(b"done source"))
    library.process_next()
    active = library.accept("pending.txt",io.BytesIO(b"pending source"))
    with TestClient(create_app(library,start_worker=False),base_url=HOST) as client:
        endpoint = "/api/import-history/clear"
        records = [{"kind":"job","id":entry["id"]} for entry in (done,active)]
        assert client.post(endpoint,json={"records":records}).status_code == 409
        with library.storage.connect(write=True) as db:
            assert not library.storage.job(db,done["id"]).get("historyHidden")
            pending = library.storage.job(db,active["id"])
            pending["status"] = "working"
            library.storage.put_job(db,pending)
        assert client.post(endpoint,json={"records":[{"kind":"item","id":active["itemId"]}]}).status_code == 409
        assert client.post(endpoint,json={"records":[{"kind":"invalid","id":"bad"}]}).status_code == 400
        library.recover()
        assert library.process_next()
        assert library.item(active["itemId"])["status"] == "ready"

import io

import pytest
from fastapi.testclient import TestClient

from seorap.application import Library, LibraryError
from seorap.storage import Storage
from seorap.web import create_app


def test_delete_removes_search_jobs_and_all_unshared_original_versions(tmp_path):
    library = Library(Storage(tmp_path))
    initial = library.accept("first.txt", io.BytesIO(b"searchable original"))
    key = initial["itemId"]
    library.process_next()
    first = library.item(key)["blob"]
    library.accept("new.txt", io.BytesIO(b"replacement text"), key)
    library.process_next()
    current = library.item(key)["blob"]
    library.accept("duplicate.txt", io.BytesIO(b"replacement text"))

    with TestClient(create_app(library,start_worker=False),base_url="http://127.0.0.1:8765") as client:
        url = f"/api/items/{key}"
        assert client.delete(url,headers={"origin":"https://elsewhere.test"}).status_code == 403
        assert client.delete(url).json() == {"deleted":key}
        assert client.delete(url).json() == {"deleted":key}
        assert client.get("/api/library").json()["items"] == []
        assert client.get("/api/library").json()["jobs"] == []
        assert client.get("/api/search",params={"term":"replacement"}).json()["ids"] == []
        assert client.post(f"/api/jobs/{initial['id']}/retry").status_code == 404
        assert client.put(url,json={"title":"Stale editor","type":"memo","bodyText":"resurrect"}).status_code == 404
        for blob in (first,current):
            assert client.get(f"/api/blobs/{blob['sha']}",params={"filename":"original.txt"}).status_code == 404
    assert library.accept("again.txt",io.BytesIO(b"replacement text"))["status"] == "queued"


def test_delete_preserves_shared_blob_and_workbench_excerpts(tmp_path):
    library = Library(Storage(tmp_path))
    job = library.accept("report.txt",io.BytesIO(b"shared source"))
    library.process_next()
    key = job["itemId"]
    original = library.item(key)
    survivor = {**original,"id":"another-document"}
    with library.storage.connect(write=True) as db:
        library.storage.put_item(db,survivor)
        library.storage.put_setting(db,"map-relations:another-document",{
            "connections":[{"targetId":key}],"anchorToken":survivor["sourceToken"],"targetTokens":{key:original["sourceToken"]}})
    studio = {"cards":[{"id":"quote","itemId":key,"title":"My quotation","quote":"shared source",
                        "sourceBody":"shared source","location":"문단 1","note":"Keep my opinion"},
                       {"id":"personal","title":"My note","note":"Keep this"}],
              "scenes":[{"id":"view","frame":{"item":key,"topic":"school","mode":"2d"},"target":"item:read","note":"Keep scene"}]}
    library.update_studio(studio,0)
    library.delete_item(key)
    snapshot = library.snapshot()
    quote = snapshot["studio"]["cards"][0]
    assert quote["sourceDeleted"] is True and "itemId" not in quote
    assert quote["quote"] == "shared source" and quote["note"] == "Keep my opinion"
    assert snapshot["studio"]["cards"][1] == studio["cards"][1]
    assert snapshot["studio"]["scenes"][0]["frame"]["item"] is None
    assert snapshot["studio"]["scenes"][0]["target"] == ""
    assert library.storage.blob_path(original["blob"]["sha"]).is_file()
    assert library.search(["shared"]) == ["another-document"]
    with pytest.raises(LibraryError) as conflict:
        library.update_studio(studio,1)
    assert conflict.value.status == 409
    with library.storage.connect() as db:
        assert library.storage.setting(db,"map-relations:another-document",None) is None
    library.delete_item("another-document")
    assert not library.storage.blob_path(original["blob"]["sha"]).exists()
    saved = library.update_studio(studio,snapshot["revision"])
    assert "itemId" not in saved["studio"]["cards"][0]
    assert saved["studio"]["scenes"][0]["frame"]["item"] is None


def test_deleting_during_parsing_cannot_recreate_job_or_item(tmp_path):
    library = Library(Storage(tmp_path))
    key = library.accept("running.txt",io.BytesIO(b"in flight"))["itemId"]

    def parser(path,fmt):
        library.delete_item(key)
        return [{"location":"문단 1","text":"late parser result"}]

    library.parser = parser
    assert library.process_next()
    assert library.snapshot()["items"] == []
    assert library.snapshot()["jobs"] == []
    library.recover()
    assert not library.process_next()


def test_deleted_sample_stays_deleted_and_explicit_backup_import_can_restore(tmp_path):
    library = Library(Storage(tmp_path))
    library.save_item("sample-note",{"title":"Example","type":"memo","bodyText":"example body"})
    example = {**library.item("sample-note"),"sample":True}
    with library.export_bundle() as archive:
        backup = io.BytesIO(archive.read())
    library.delete_item("sample-note")
    restarted = Library(Storage(tmp_path))
    restarted.seed([example])
    assert restarted.snapshot()["items"] == []
    assert restarted.import_bundle(backup)["items"] == 1
    assert restarted.item("sample-note")["title"] == "Example"
    restarted.save_item("sample-note",{"note":"Restored"})

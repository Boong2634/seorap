import io
import json
import zipfile

import pytest

from seorap.application import Library, LibraryError
from seorap.storage import Storage


@pytest.fixture
def library(tmp_path):
    return Library(Storage(tmp_path))


def upload(library, name, content, item_id=None):
    return library.accept(name, io.BytesIO(content), item_id)


def test_upload_extract_search_and_deduplicate(library):
    job = upload(library, "brand.md", "# 리뉴얼\n\n브랜드 조사 예산 600,000원".encode())
    assert job["status"] == "queued"
    assert library.process_next()
    item = library.snapshot()["items"][0]
    assert item["status"] == "ready"
    assert item["segments"][0]["location"] == "리뉴얼"
    assert library.search(["브랜드", "600000"]) == [item["id"]]
    assert library.search(["예산"]) == [item["id"]]
    assert upload(library, "duplicate.md", "# 리뉴얼\n\n브랜드 조사 예산 600,000원".encode())["status"] == "duplicate"
    assert len(library.snapshot()["items"]) == 1


def test_replacement_failure_preserves_original_and_retry_is_idempotent(library):
    initial = upload(library, "original.txt", b"brand baseline")
    library.process_next()
    changed = upload(library, "broken.pdf", b"invalid pdf", initial["itemId"])
    library.process_next()
    snapshot = library.snapshot()
    assert snapshot["items"][0]["filename"] == "original.txt"
    assert snapshot["jobs"][0]["status"] == "failed"
    assert library.retry(changed["id"])["status"] == "queued"
    assert library.retry(changed["id"])["id"] == changed["id"]
    library.process_next()
    assert library.snapshot()["jobs"][0]["attempts"] == 2
    upload(library, "valid.txt", b"new brand source", initial["itemId"])
    library.process_next()
    item = library.snapshot()["items"][0]
    assert item["versions"][0]["filename"] == "original.txt"
    assert library.storage.blob_path(item["versions"][0]["blob"]["sha"]).read_bytes() == b"brand baseline"


def test_studio_revision_conflict_and_edit_updates_search(library):
    library.save_item("memo-1", {"title":"회의 기록","type":"memo","format":"TXT","bodyText":"초기 자료"})
    library.save_item("memo-1", {"note":"새로운검색메모"})
    assert library.search(["검색메모"]) == ["memo-1"]
    library.update_studio({"cards":[{"id":"sample"}],"scenes":[]}, 0)
    with pytest.raises(LibraryError, match="작업대"):
        library.update_studio({"cards":[],"scenes":[]}, 0)


def test_portable_backup_round_trip_does_not_overwrite(library, tmp_path):
    job = upload(library, "receipt.txt", b"expense evidence")
    library.process_next()
    library.update_studio({"cards":[{"id":"card","itemId":job["itemId"]}],"scenes":[]}, 0)
    with library.export_bundle() as archive:
        backup = io.BytesIO(archive.read())
    restored = Library(Storage(tmp_path / "restore"))
    assert restored.import_bundle(backup)["items"] == 1
    assert restored.snapshot()["studio"]["cards"][0]["itemId"] == job["itemId"]
    restored.save_item(job["itemId"], {"note":"보존할 메모"})
    backup.seek(0)
    assert restored.import_bundle(backup)["items"] == 0
    assert restored.snapshot()["items"][0]["note"] == "보존할 메모"


def test_bundle_checks_blob_hash_before_import(library):
    blob = {"sha":"a" * 64,"size":4,"type":"text/plain"}
    item = {"id":"broken","title":"broken","filename":"broken.txt","blob":blob}
    backup = io.BytesIO()
    with zipfile.ZipFile(backup,"w") as archive:
        archive.writestr("manifest.json", json.dumps({"schema":1,"items":[item]}))
        archive.writestr("blobs/"+blob["sha"],b"fake")
    backup.seek(0)
    with pytest.raises(LibraryError, match="체크섬"):
        library.import_bundle(backup)
    assert library.snapshot()["items"] == []

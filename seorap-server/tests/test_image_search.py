import io
import json

import pytest
from fastapi.testclient import TestClient

from seorap.application import Library
from seorap.storage import Storage
from seorap.vision import image_segments
from seorap.web import create_app


def test_image_lines_map_valid_coordinates_and_keep_text_without_a_valid_box():
    payload = json.dumps({"lines":[{"text":"최 종 발표", "box":[50,200,600,410]},
                                   {"text":"일정", "box":[60,550,46,710]}]})
    assert image_segments(payload) == [
        {"location": "이미지 1번째 줄", "text": "최 종 발표", "imageBox": [0.05, 0.2, 0.6, 0.41]},
        {"location": "이미지 2번째 줄", "text": "일정"},
    ]


def test_previously_archived_image_is_reprocessed_searchable_and_restorable(tmp_path):
    storage = Storage(tmp_path / "source")
    image = b"image bytes for the injected parser"
    library = Library(storage)
    old_job = library.accept("capture.png", io.BytesIO(image))
    assert library.process_next()
    item_id = old_job["itemId"]
    library.save_item(item_id, {"note": "개인 메모"})
    assert library.item(item_id)["status"] == "partial"

    box = [0.05, 0.2, 0.6, 0.41]
    library.image_parser = lambda path: [{"location": "이미지 1번째 줄", "text": "최 종 발표 32, 000원", "imageBox": box}]
    app = create_app(library, start_worker=False)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        url = f"/api/items/{item_id}/image-text"
        response = client.post(url)
        assert response.status_code == 202
        assert client.post(url).json()["id"] == response.json()["id"]
        assert library.process_next()
        assert client.get("/api/search", params={"term": "최종"}).json()["ids"] == [item_id]
        assert client.get("/api/search", params={"term": "32000원"}).json()["ids"] == [item_id]
        item = client.get("/api/library").json()["items"][0]
        assert item["segments"][0]["imageBox"] == box
        assert item["note"] == "개인 메모" and not item["versions"]
        raw = client.get(f"/api/blobs/{item['blob']['sha']}", params={"filename": "capture.png", "inline": "true"})
        assert raw.content == image

    restored = Library(Storage(tmp_path / "restored"))
    with library.export_bundle() as archive:
        restored.import_bundle(archive)
    assert restored.item(item_id)["segments"][0]["imageBox"] == box
    assert restored.search(["최종"]) == [item_id]


@pytest.mark.parametrize("error",[None,ValueError("ChatGPT 통신 오류")])
def test_image_recognition_requires_gpt_and_never_falls_back_to_document_parser(tmp_path,error):
    calls = []

    def document_parser(path,fmt):
        calls.append(fmt)
        return [{"location":"Local result","text":"unexpected local recognition"}]

    def gpt_reader(path):
        raise error

    library = Library(Storage(tmp_path),parser=document_parser,image_parser=gpt_reader if error else None)
    job = library.accept("capture.png",io.BytesIO(b"test original"))
    assert library.process_next()
    item = library.item(job["itemId"])
    assert not calls
    assert not item["segments"] and not item.get("imageTextProvider")
    assert item["status"] == ("failed" if error else "partial")
    assert "ChatGPT" in item["reason"]
    assert library.storage.blob_path(item["blob"]["sha"]).read_bytes() == b"test original"

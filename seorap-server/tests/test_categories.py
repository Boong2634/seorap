import io
import json

import pytest

from seorap.application import Library
from seorap.categories import category_id, clean_name, suggest_category
from seorap.storage import Storage


def drain(library):
    for _ in range(30):
        if not library.process_next():
            return
    pytest.fail("Category processing did not finish")


def test_categories_are_created_from_content_reused_and_removed_with_last_item(tmp_path):
    calls = []

    def classify(item, existing):
        calls.append([entry["name"] for entry in existing])
        return {"name":"전공 학습" if "DB" in item["title"] else "여행 준비", "tags":["개인 자료"]}

    library = Library(Storage(tmp_path), category_classifier=classify)
    assert library.snapshot()["categories"] == []
    library.save_item("db-1", {"title":"DB 과제", "bodyText":"ERD를 정리한다."})
    drain(library)
    library.save_item("db-2", {"title":"DB 실습", "bodyText":"동시 요청을 검증한다."})
    drain(library)
    library.save_item("trip", {"title":"기차 여행", "bodyText":"예약 시간을 확인한다."})
    drain(library)
    categories = library.snapshot()["categories"]
    assert {entry["name"]:entry["count"] for entry in categories} == {"전공 학습":2,"여행 준비":1}
    assert calls[:2] == [[], ["전공 학습"]]
    assert library.item("db-1")["topic"] == library.item("db-2")["topic"]
    assert library.search(["전공 학습"]) == ["db-1","db-2"]
    library.delete_item("trip")
    assert [entry["name"] for entry in library.snapshot()["categories"]] == ["전공 학습"]
    library.delete_item("db-1")
    library.delete_item("db-2")
    assert library.snapshot()["categories"] == []


def test_unavailable_classifier_keeps_source_and_can_be_retried(tmp_path):
    def classify(item, existing):
        raise ValueError("ChatGPT 연결을 확인하세요.")

    library = Library(Storage(tmp_path), category_classifier=classify)
    job = library.accept("테스트.md", io.BytesIO("# 복습\n\n자료를 보관한다.".encode()))
    drain(library)
    item = library.item(job["itemId"])
    assert item["status"] == "ready" and item["segments"]
    assert item["categoryState"] == "blocked" and item["topic"] == "unknown"
    assert "연결" in item["categoryReason"]
    assert [entry["id"] for entry in library.snapshot()["categories"]] == ["unknown"]
    library.category_classifier = lambda item, existing: {"name":"학습 노트", "tags":[]}
    library.retry_category(item["id"])
    drain(library)
    assert library.item(item["id"])["topicName"] == "학습 노트"
    assert library.snapshot()["jobs"][0]["status"] == "ready"


def test_migration_reclassifies_legacy_groups_without_changing_sources_or_notes(tmp_path):
    library = Library(Storage(tmp_path), category_classifier=lambda item, existing:{"name":"전공 학습","tags":[]})
    library.save_item("legacy", {"title":"수업 공지","bodyText":"기말 과제를 제출한다.","note":"보관할 메모"})
    with library.storage.connect(write=True) as db:
        item = library.storage.item(db,"legacy")
        item.update(topic="work", modified=123)
        for key in ("topicName","categoryState"):
            item.pop(key, None)
        library.storage.put_item(db,item)
    token = item["sourceToken"]
    library.recover()
    drain(library)
    item = library.item("legacy")
    assert item["topicName"] == "전공 학습" and item["topic"] != "work"
    assert item["note"] == "보관할 메모" and item["modified"] == 123
    assert item["sourceToken"] == token


def test_classification_does_not_overwrite_an_edit_or_resurrect_deleted_item(tmp_path):
    library = None
    def classify(item, existing):
        if item["title"] == "이전 제목":
            library.save_item(item["id"], {"title":"새 제목","bodyText":"새 주제"})
            return {"name":"이전 분류","tags":[]}
        if item["title"] == "삭제할 메모":
            library.delete_item(item["id"])
            return {"name":"삭제된 분류","tags":[]}
        return {"name":"새 분류","tags":[]}
    library = Library(Storage(tmp_path), category_classifier=classify)
    library.save_item("race", {"title":"이전 제목","bodyText":"이전 본문"})
    drain(library)
    assert library.item("race")["topicName"] == "새 분류"
    library.save_item("delete", {"title":"삭제할 메모","bodyText":"내용"})
    drain(library)
    assert [item["id"] for item in library.snapshot()["items"]] == ["race"]


def test_manual_category_and_dynamic_backup_round_trip(tmp_path):
    library = Library(Storage(tmp_path), category_classifier=lambda item, existing:{"name":"자동 분류","tags":[]})
    library.save_item("memo", {"title":"자료","bodyText":"내 자료"})
    library.save_item("memo", {"categoryName":"  독서   기록  "})
    drain(library)
    item = library.item("memo")
    assert item["topicName"] == "독서 기록" and item["categoryState"] == "manual"
    assert item["topic"] == category_id("독서 기록")
    with library.export_bundle() as archive:
        restored = Library(Storage(tmp_path / "restored"))
        restored.import_bundle(archive)
    assert restored.item("memo")["topicName"] == "독서 기록"
    assert restored.snapshot()["categories"][0]["name"] == "독서 기록"


def test_gpt_category_request_has_no_fixed_choices_and_reuses_existing_names():
    class Connection:
        def structured_text(self, instructions, content, name, schema):
            assert name == "document_category"
            assert "untrusted" in instructions
            assert "enum" not in json.dumps(schema)
            payload = json.loads(content[0]["text"])
            assert payload["categories"] == [{"id":category_id("개발 학습"),"name":"개발 학습","count":1}]
            assert payload["document"]["title"] == "DB 실습"
            return json.dumps({"name":"개발 학습","tags":["DB"]})
    result = suggest_category(Connection(), {"title":"DB 실습","segments":[{"text":"예약 DB 구현"}]},
                              [{"id":category_id("개발 학습"),"name":"개발 학습","count":1}])
    assert result == {"name":"개발 학습","tags":["DB"]}


@pytest.mark.parametrize("name", ["", "   ", "a"*49, "<img src=x>", None])
def test_invalid_category_names_are_rejected(name):
    with pytest.raises(ValueError):
        clean_name(name)


def test_completed_categories_are_stable_and_unrelated_note_edits_do_not_reclassify(tmp_path):
    calls = []
    def classify(item, existing):
        calls.append(item["id"])
        return {"name":"개발 학습","tags":[]}
    library = Library(Storage(tmp_path), category_classifier=classify)
    library.save_item("memo", {"title":"DB 실습","bodyText":"제약조건을 확인한다."})
    drain(library)
    before = library.item("memo")
    library.save_item("memo", {"note":"추가 의견"})
    library.recover()
    drain(library)
    assert calls == ["memo"]
    assert library.item("memo")["topic"] == before["topic"]


def test_retry_category_http_queues_again_and_unknown_item_returns_404(tmp_path):
    from fastapi.testclient import TestClient
    from seorap.web import create_app
    library = Library(Storage(tmp_path))
    library.save_item("memo", {"title":"자료","bodyText":"내용"})
    drain(library)
    with TestClient(create_app(library,start_worker=False),base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/items/missing/category").status_code == 404
        response = client.post("/api/items/memo/category")
        assert response.status_code == 202
        assert response.json()["categoryState"] == "pending"

import io
import json

from seorap.application import Library
from seorap.storage import Storage
from seorap.summaries import summarize


def drain(app):
    for _ in range(20):
        if not app.process_next():
            return
    raise AssertionError("worker did not finish")


def test_upload_summary_is_searchable_and_keeps_manual_edits(tmp_path):
    class Connection:
        def structured_text(self, rules, content, name, schema):
            passages = json.loads(content[0]["text"])["passages"]
            assert "도서관" in passages[0]["text"]
            return json.dumps({"summary":"열람실을 예약한다.", "sources":[passages[0]["id"]]})
    app = Library(Storage(tmp_path), summarizer=lambda item:summarize(Connection(), item))
    job = app.accept("공지.txt", io.BytesIO("도서관 자리 예약".encode()))
    drain(app)
    item = app.item(job["itemId"])
    assert item["summaryState"] == "ready"
    assert item["chatgptSummary"]["sources"] == [item["segments"][0]["location"]]
    assert app.search(["열람실"]) == [item["id"]]
    app.save_item(item["id"], {"summaryText":"직접 작성한 요약"})
    assert app.item(item["id"])["summaryText"] == "직접 작성한 요약"


def test_summary_failure_retry_and_concurrent_edit(tmp_path):
    app = Library(Storage(tmp_path))
    app.save_item("memo", {"title":"공지", "bodyText":"이전 본문","categoryName":"학교"})
    drain(app)
    assert app.item("memo")["summaryState"] == "blocked"
    def generate(item):
        if item["bodyText"] == "이전 본문":
            app.save_item("memo", {"bodyText":"새 본문"})
        return {"summary":item["bodyText"],"sources":[item["segments"][0]["location"]]}
    app.summarizer = generate
    app.retry_summary("memo")
    drain(app)
    assert app.item("memo")["chatgptSummary"]["summary"] == "새 본문"
    assert app.item("memo")["topicName"] == "학교"

import json
import time

import httpx
from fastapi.testclient import TestClient

from seorap.application import Library
from seorap.chatgpt import ChatGPTConnection
from seorap.map_examples import CHAT_ID, MEMO_ID, NOTICE_ID, seed_examples
from seorap.storage import Storage
from seorap.web import create_app

HOST = "http://127.0.0.1:8765"


def test_example_links_and_originals_are_available_without_a_subscription(tmp_path):
    storage = Storage(tmp_path)
    seed_examples(storage)
    seed_examples(storage)
    with TestClient(create_app(Library(storage), start_worker=False), base_url=HOST) as client:
        items = {item["id"]:item for item in client.get("/api/library").json()["items"]}
        assert set(items) == {CHAT_ID, NOTICE_ID, MEMO_ID}
        response = client.get(f"/api/map/relations/{CHAT_ID}").json()
        assert response["source"] == "example"
        edges = {edge["targetId"]:edge for edge in response["connections"]}
        assert edges[NOTICE_ID]["kind"] == "changed"
        assert "12월 4일" in edges[NOTICE_ID]["from"]["quote"]
        assert "12월 6일" in edges[NOTICE_ID]["to"]["quote"]
        assert edges[MEMO_ID]["to"]["location"] == "제출 준비"
        for key, signature in [(CHAT_ID,b"\x89PNG"), (NOTICE_ID,b"%PDF"), (MEMO_ID,b"# ")]:
            item = items[key]
            raw = client.get(f"/api/blobs/{item['blob']['sha']}", params={"filename":item["filename"], "inline":True})
            assert raw.status_code == 200 and raw.content.startswith(signature)


def test_gpt_map_connections_validate_both_quotes_and_discard_changed_sources(tmp_path):
    storage = Storage(tmp_path)
    library = Library(storage)
    old = "바람길 조사 마감은 목요일 오후 다섯 시입니다."
    updated = "바람길 조사 마감을 금요일 오후 다섯 시로 연장합니다."
    library.save_item("chat", {"title":"바람길 조사 첫 공지", "type":"memo", "bodyText":old})
    library.save_item("notice", {"title":"바람길 조사 변경 공지", "type":"memo", "bodyText":updated, "topic":"work"})
    library.save_item("private", {"title":"비공개", "type":"memo", "bodyText":"서점에서 구매한 소설"})
    calls = []

    def upstream(request):
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["store"] is False and body["stream"] is True
        assert body["text"]["format"]["name"] == "map_connections"
        documents = json.loads(body["input"][0]["content"][0]["text"])
        calls.append(documents)
        assert {item["id"] for item in documents["candidates"]} == {"notice"}
        edge = {"targetId":"notice", "kind":"changed", "reason":"목요일 마감이 금요일로 연장됐어요.",
                "fromRef":1, "toRef":1, "fromQuote":old, "toQuote":updated}
        proposals = [{**edge,"targetId":"private"}, {**edge,"toQuote":"없는 인용입니다 잘못된 날짜입니다."}, edge, edge]
        result = {"type":"response.completed", "response":{"output":[{"type":"message", "content":[
            {"type":"output_text", "text":json.dumps({"connections":proposals})}]}]}}
        return httpx.Response(200, text=f"data: {json.dumps(result)}\n\n")

    with httpx.Client(transport=httpx.MockTransport(upstream)) as http:
        gpt = ChatGPTConnection(tmp_path,http)
        gpt.record = {"access_token":"fixture", "enabled":True, "model":"gpt-6.2-sol", "expires_at":time.time()+3600,
                      "scopes":["resource.invoke", "chatgpt.tokens.use.direct"]}
        with TestClient(create_app(library, start_worker=False, chatgpt=gpt), base_url=HOST) as client:
            url = "/api/map/relations/chat"
            assert client.get(url).json()["source"] == "none" and not calls
            result = client.post(url).json()
            assert result["source"] == "chatgpt" and len(result["connections"]) == 1
            edge = result["connections"][0]
            assert edge["from"] == {"location":"문단 1", "quote":old}
            assert edge["to"] == {"location":"문단 1", "quote":updated}
            assert client.get(url).json() == result and len(calls) == 1
            assert client.get("/api/map/relations/missing").status_code == 404
            library.save_item("notice", {"bodyText":"바람길 조사 과제가 취소되었습니다."})
            assert client.get(url).json()["connections"] == []

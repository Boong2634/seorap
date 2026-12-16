import io
import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from PIL import Image

from seorap.application import Library
from seorap.chatgpt import ChatGPTConnection
from seorap.parsers import ImageRecognitionUnavailable
from seorap.storage import Storage
from seorap.vision import read_image
from seorap.web import create_app


def test_chatgpt_login_enables_vision_only_after_usage_confirmation(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    public.update(kid="test", alg="RS256")
    requests = []
    client_id = "oaiapp_seorap_example"
    authorize = {}
    force_limit = False

    def upstream(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/token"):
            form = parse_qs(request.content.decode())
            assert form["client_id"] == [client_id]
            assert form["redirect_uri"] == ["http://127.0.0.1:8765/auth/callback"]
            assert form["resource"] == ["https://api.openai.com/v1"]
            identity = jwt.encode(dict(iss="https://auth.openai.com", sub="user", aud=client_id,
                                       iat=int(time.time()), exp=int(time.time())+300,
                                       nonce=authorize["nonce"][0]), key, algorithm="RS256", headers={"kid":"test"})
            return httpx.Response(200, json=dict(token_type="Bearer", access_token="plan-token", refresh_token="renew",
                                                id_token=identity, expires_in=3600, scope="resource.invoke chatgpt.tokens.use.direct"))
        if request.url.path.endswith("jwks.json"):
            return httpx.Response(200, json={"keys":[public]})
        assert request.headers["Authorization"] == "Bearer plan-token"
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"models":[{"slug":"gpt-6.2-sol", "visibility":"list"}]})
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        assert body["store"] is False and body["stream"] is True
        assert body["model"] == "gpt-6.2-sol"
        assert body["input"][0]["content"][0]["image_url"].startswith("data:image/jpeg;base64,")
        data = {"lines":[{"text":"최 종 발표 32,000원", "box":[80, 190, 740, 235]}]}
        event = {"type":"response.completed","response":{"output":[{"type":"message","content":[{"type":"output_text","text":json.dumps(data)}]}]}}
        if force_limit:
            event = {"type":"response.failed", "response":{"error":{"code":"subscription_sharing_usage_limit_exceeded"}}}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")

    storage = Storage(tmp_path)
    image = io.BytesIO()
    Image.new("RGB", (120, 100), 'white').save(image, "PNG")
    source = image.getvalue()
    connection = ChatGPTConnection(tmp_path, httpx.Client(transport=httpx.MockTransport(upstream)))
    library = Library(storage, image_parser=lambda path: read_image(path, connection))
    with TestClient(create_app(library, start_worker=False, chatgpt=connection), base_url="http://127.0.0.1:8765") as client:
        item = client.post("/api/files", params={"filename":"capture.png"}, content=source).json()
        assert library.process_next()
        assert library.item(item["itemId"])["status"] == "partial"
        assert not requests
        link = client.post("/api/chatgpt/connect").json()["url"]
        authorize.update(parse_qs(urlsplit(link).query))
        assert authorize["client_id"] == ["dynamic_agent_client"]
        assert authorize["code_challenge_method"] == ["S256"]
        callback = {"state":authorize["state"][0], "code":"example", "client_id":client_id}
        assert client.get("/auth/callback", params={**callback,"state":"wrong"}, follow_redirects=False).status_code == 400
        assert client.get("/auth/callback", params=callback, follow_redirects=False).status_code == 303
        assert client.get("/api/usage").json()["status"] == "confirm"
        assert client.post("/api/chatgpt/enable", json={}).status_code == 400
        assert client.post("/api/chatgpt/enable", json={"includedOnly":True}).json()["active"]
        assert client.post(f"/api/items/{item['itemId']}/image-text").status_code == 202
        assert library.process_next()
        indexed = library.item(item["itemId"])
        assert indexed["imageTextProvider"] == "chatgpt"
        assert indexed["segments"][0]["imageBox"] == [0.08, 0.19, 0.74, 0.235]
        assert library.search(["최종"]) == [item["itemId"]]
        assert storage.blob_path(indexed["blob"]["sha"]).read_bytes() == source

        force_limit = True
        for index in (1, 2):
            other = io.BytesIO()
            Image.new("RGB", (120+index, 100), 'white').save(other, "PNG")
            saved = client.post("/api/files", params={"filename":f"other{index}.png"}, content=other.getvalue()).json()
            assert library.process_next()
            assert library.item(saved["itemId"])["status"] == "partial"
        assert client.get("/api/usage").json()["status"] == "paused"
        assert requests.count("/v1/responses") == 2


def test_unavailable_chatgpt_preserves_legacy_image_text(tmp_path):
    storage = Storage(tmp_path)
    original = {"location":"이미지 1번째 줄", "text":"이전 인식 결과", "imageBox":[0.1,0.1,0.2,0.2]}
    library = Library(storage)
    item_id = library.accept("older.jpg", io.BytesIO(b"original bytes"))["itemId"]
    library.process_next()
    with storage.connect(write=True) as db:
        legacy = storage.item(db,item_id)
        legacy.update(segments=[original],status="ready")
        storage.put_item(db,legacy)
    initial = library.item(item_id)

    def unavailable(path):
        raise ImageRecognitionUnavailable("ChatGPT 계정을 연결하세요.")

    updated = Library(storage, image_parser=unavailable)
    job = updated.read_image(item_id)
    assert updated.process_next()
    assert updated.snapshot()["jobs"][0]["id"] == job["id"]
    assert updated.snapshot()["jobs"][0]["status"] == "partial"
    assert updated.item(item_id)["sourceToken"] == initial["sourceToken"]
    assert updated.item(item_id)["segments"] == [original]
    assert updated.search(["이전 인식"]) == [item_id]

import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import uuid
from pathlib import Path
from threading import RLock
from urllib.parse import urlencode

import httpx
import jwt

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
REVOKE = ISSUER + "/api/accounts/oauth/revoke"
JWKS = ISSUER + "/.well-known/jwks.json"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
SCOPES = "openid profile email offline_access resource.invoke " + PLAN_SCOPE
VISION_MODELS = ("gpt-6.2-sol", "gpt-6.1-sol")
USAGE_LIMIT = "ChatGPT 구독 사용 한도에 도달했습니다. 사용량을 확인한 뒤 서랍 설정에서 다시 시작하세요."


class ChatGPTError(ValueError):
    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


class ChatGPTConnection:
    def __init__(self, directory, client=None):
        self.directory = Path(directory) / ".chatgpt"
        self.path = self.directory / "session.json"
        self.client = client if client is not None else httpx.Client(timeout=httpx.Timeout(65, connect=12))
        self.lock = RLock()
        self.pending = None
        try:
            self.record = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.record = {}

    def save(self, changes):
        record = {**self.record, **changes}
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(record, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, self.path)
        finally:
            Path(name).unlink(missing_ok=True)
        self.record = record

    def start(self, callback):
        with self.lock:
            if not self.record.get("host_id"):
                self.save({"host_id": f"urn:uuid:{uuid.uuid4()}"})
            state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
            digest = hashlib.sha256(verifier.encode()).digest()
            client_id = self.record.get("client_id")
            self.pending = (state, nonce, verifier, callback, client_id, time.monotonic() + 600)
            parameters = {"client_id":client_id or "dynamic_agent_client", "ext_agent_host_id":self.record["host_id"],
                          "response_type":"code", "redirect_uri":callback, "scope":SCOPES, "resource":RESOURCE,
                          "state":state, "nonce":nonce, "code_challenge_method":"S256",
                          "code_challenge":base64.urlsafe_b64encode(digest).decode().rstrip("=")}
            if not client_id:
                parameters["agent_name_hint"] = "Seorap"
            elif PLAN_SCOPE not in self.record.get("scopes", []):
                parameters["prompt"] = "consent"
            return AUTHORIZE + "?" + urlencode(parameters), state

    def finish(self, state, cookie, code, issued_id, error):
        with self.lock:
            pending = self.pending
            if (not pending or time.monotonic() > pending[-1] or not state or not cookie
                    or not secrets.compare_digest(state.encode(), pending[0].encode())
                    or not secrets.compare_digest(cookie.encode(), pending[0].encode())):
                raise ChatGPTError("로그인 요청이 만료되었거나 일치하지 않습니다. 서랍에서 다시 시작하세요.", 400)
            self.pending = None
            if error or not code:
                return "cancelled"
            _, nonce, verifier, callback, client_id, _ = pending
            if client_id and issued_id and client_id != issued_id:
                return "failed"
            client_id = client_id or issued_id
            if not client_id or not re.fullmatch(r"oaiapp_[A-Za-z0-9_-]{1,160}", client_id):
                return "failed"
            try:
                result = self.exchange(client_id, grant_type="authorization_code", code=code,
                                       code_verifier=verifier, redirect_uri=callback)
                identity = self.verify_identity(result.get("id_token"), client_id, nonce)
                if self.record.get("subject") not in (None, identity["sub"]):
                    return "failed"
                session = self.token_values(result)
            except (ChatGPTError, jwt.PyJWTError, ValueError, TypeError, KeyError):
                return "failed"
            self.save({**session, "client_id":client_id, "subject":identity["sub"],
                       "email":identity.get("email") if identity.get("email_verified") is True else None,
                       "enabled":False, "paused":False, "model":None})
            return "connected"

    def verify_identity(self, token, client_id, nonce):
        if not isinstance(token, str):
            raise ChatGPTError("ChatGPT 로그인 응답에서 계정을 확인하지 못했습니다.")
        kid = jwt.get_unverified_header(token).get("kid")
        raw = self.json_request("GET", JWKS)
        key = next((entry for entry in raw.get("keys", []) if kid and entry.get("kid") == kid), None)
        if key is None:
            raise ChatGPTError("ChatGPT 로그인 서명을 확인할 수 없습니다.")
        claims = jwt.decode(token, jwt.PyJWK.from_dict(key, algorithm="RS256").key, algorithms=["RS256"],
                            audience=client_id, issuer=ISSUER, leeway=5,
                            options={"require":["exp", "iat", "sub", "nonce"]})
        if claims["nonce"] != nonce or not claims["sub"]:
            raise ChatGPTError("ChatGPT 계정 검증에 실패했습니다.")
        return claims

    def json_request(self, method, url, **kwargs):
        try:
            response = self.client.request(method, url, **kwargs)
            result = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise ChatGPTError("ChatGPT에 연결하지 못했습니다. 잠시 후 다시 시도하세요.") from error
        if not isinstance(result, dict):
            raise ChatGPTError("ChatGPT 응답을 읽을 수 없습니다.")
        if response.is_error:
            error = result.get("error")
            code = error.get("code") if isinstance(error, dict) else error
            if code in {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
                        "refresh_token_invalidated", "refresh_token_reused"}:
                raise ChatGPTError("ChatGPT 로그인이 만료되었습니다. 서랍 설정에서 다시 연결하세요.", 401)
            self.raise_response_error(response.status_code, code)
        return result

    def exchange(self, client_id, **data):
        return self.json_request("POST", TOKEN, data={**data, "client_id":client_id, "resource":RESOURCE})

    def token_values(self, result, *, refreshing=False):
        token_type = result.get("token_type")
        expires = result.get("expires_in")
        access, refresh = result.get("access_token"), result.get("refresh_token")
        if (not isinstance(token_type, str) or token_type.casefold() != "bearer" or type(expires) not in (int, float)
                or not 0 < expires <= 86400 or not isinstance(access, str) or not access):
            raise ChatGPTError("ChatGPT 로그인 응답이 올바르지 않습니다.")
        scopes = result.get("scope", " ".join(self.record.get("scopes", [])) if refreshing else "")
        if not isinstance(scopes, str) or (refresh is not None and not isinstance(refresh, str)):
            raise ChatGPTError("ChatGPT 권한 정보를 읽을 수 없습니다.")
        return {"access_token":access, "refresh_token":refresh, "expires_at":time.time()+expires,
                "scopes":scopes.split()}

    def status(self):
        with self.lock:
            record = self.record
            if not record.get("access_token"):
                status = "disconnected"
            elif not {PLAN_SCOPE, "resource.invoke"} <= set(record["scopes"]):
                status = "permission"
            elif record.get("paused"):
                status = "paused"
            elif not record.get("enabled"):
                status = "confirm"
            else:
                status = "active"
            return {"active":status == "active", "mode":"chatgpt", "paidApi":False, "status":status,
                    "account":record.get("email") if status != "disconnected" else None, "model":record.get("model")}

    def usable_token(self):
        with self.lock:
            record = self.record
            if not record.get("access_token"):
                raise ChatGPTError("서랍 설정에서 ChatGPT 구독을 연결하면 이미지의 글자를 읽을 수 있습니다.", 409)
            if record["expires_at"] <= time.time() + 30 and record.get("refresh_token"):
                try:
                    result = self.exchange(record["client_id"], grant_type="refresh_token",
                                           refresh_token=record["refresh_token"])
                    if not result.get("refresh_token"):
                        raise ChatGPTError("ChatGPT 갱신 응답이 올바르지 않습니다.")
                    self.save(self.token_values(result, refreshing=True))
                except ChatGPTError as error:
                    if error.status == 401:
                        self.clear_session()
                    raise
                record = self.record
            if record["expires_at"] <= time.time():
                self.clear_session()
                raise ChatGPTError("ChatGPT 로그인이 만료되었습니다. 서랍 설정에서 다시 연결하세요.", 401)
            if not {PLAN_SCOPE, "resource.invoke"} <= set(record["scopes"]):
                raise ChatGPTError("ChatGPT 연결에서 구독 사용 권한을 허용하세요.", 403)
            return record["access_token"]

    def enable(self):
        with self.lock:
            token = self.usable_token()
            catalog = self.json_request("GET", RESOURCE+"/models", headers={"Authorization":f"Bearer {token}"})
            models = {entry.get("slug") for entry in catalog.get("models", [])
                      if isinstance(entry, dict) and entry.get("visibility") == "list"}
            model = next((name for name in VISION_MODELS if name in models), None)
            if not model:
                raise ChatGPTError("이 ChatGPT 계정에서 사용할 이미지 인식 모델을 찾지 못했습니다.", 403)
            self.save({"enabled":True, "paused":False, "model":model})
            return self.status()

    def inference_access(self):
        with self.lock:
            if self.record.get("paused"):
                raise ChatGPTError(USAGE_LIMIT, 429)
            if not self.record.get("enabled"):
                raise ChatGPTError("서랍 설정에서 ChatGPT 구독을 연결하고 구독 사용을 켜 주세요.", 409)
            return self.usable_token(), self.record["model"]

    def structured_text(self, instructions, content, name, schema):
        token, model = self.inference_access()
        body = {"model":model, "store":False, "stream":True, "instructions":instructions,
                "input":[{"role":"user", "content":content}],
                "text":{"format":{"type":"json_schema", "name":name, "strict":True, "schema":schema}}}
        try:
            with self.client.stream("POST", RESOURCE+"/responses", json=body,
                                    headers={"Authorization":f"Bearer {token}", "Accept":"text/event-stream"}) as response:
                return self.completed_text(response, token)
        except httpx.HTTPError as error:
            raise ChatGPTError("ChatGPT에 연결하지 못했습니다. 인터넷 연결을 확인한 뒤 다시 시도하세요.") from error
        except (json.JSONDecodeError, TypeError, KeyError, AttributeError) as error:
            raise ChatGPTError("ChatGPT 응답을 읽을 수 없습니다. 다시 시도하세요.") from error

    def completed_text(self, response, token):
        if response.is_error:
            try:
                body = json.loads(response.read())
                code = body.get("error", {}).get("code")
            except (ValueError, AttributeError):
                code = None
            self.raise_response_error(response.status_code, code, token)

        deadline, data = time.monotonic() + 150, []
        for line in response.iter_lines():
            if time.monotonic() > deadline:
                raise ChatGPTError("ChatGPT 응답 시간이 초과되었습니다. 다시 시도하세요.")
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
            if line or not data:
                continue
            message, data = "\n".join(data), []
            if message == "[DONE]":
                break
            event = json.loads(message)
            kind = event.get("type")
            if kind in {"response.failed", "error"}:
                code = (event.get("response", {}).get("error") or {}).get("code") or event.get("code")
                self.raise_response_error(502, code, token)
            if kind == "response.incomplete":
                break
            if kind == "response.completed":
                return "".join(part["text"] for item in event["response"]["output"] if item.get("type") == "message"
                               for part in item["content"] if part.get("type") == "output_text")
        raise ChatGPTError("ChatGPT 응답이 중간에 끊겼습니다. 다시 시도하세요.")

    def raise_response_error(self, status, code, token=None):
        with self.lock:
            same_session = token is not None and token == self.record.get("access_token")
            if code == "subscription_sharing_usage_limit_exceeded" or status == 429:
                if same_session:
                    self.save({"paused":True})
                raise ChatGPTError(USAGE_LIMIT, 429)
            if code == "subscription_sharing_usage_unavailable":
                raise ChatGPTError("ChatGPT 구독 사용량을 확인할 수 없습니다. 잠시 후 다시 시도하세요.")
            if status in {401, 403}:
                if same_session:
                    self.save({"enabled":False, "scopes":[]})
                raise ChatGPTError("ChatGPT 구독 사용 권한을 확인하지 못했습니다. 서랍 설정에서 다시 연결하세요.", status)
            raise ChatGPTError("ChatGPT 요청을 완료하지 못했습니다. 다시 시도하세요.")

    def clear_session(self):
        self.save(dict(access_token=None, refresh_token=None, expires_at=0, scopes=[],
                       enabled=False, paused=False, model=None))

    def disconnect(self):
        with self.lock:
            self.pending = None
            record = self.record
            self.clear_session()
            if not record.get("refresh_token"):
                return True
        try:
            response = self.client.post(REVOKE, data={"token":record["refresh_token"], "token_type_hint":"refresh_token",
                                                     "client_id":record["client_id"]})
            return response.status_code == 200
        except httpx.HTTPError:
            return False

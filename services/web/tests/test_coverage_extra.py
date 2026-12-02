from __future__ import annotations

import asyncio
import io
import json
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import quote_plus
from uuid import uuid4
from zipfile import ZipFile

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

os.environ.setdefault("BBAGENT_DB_URL", "memory://")
os.environ.pop("BBAGENT_KAFKA", None)

import backend.app as web_app
from backend import demo
from backend import documents as document_utils
from backend.app import app
from backend.db import PostgresWebStore, normalize_pg_dsn


@pytest.fixture(autouse=True)
def _restore_globals():
    original = (web_app.BROKERS, web_app.BANK_URL)
    web_app.limiter.reset()
    yield
    web_app.BROKERS, web_app.BANK_URL = original
    web_app.limiter.reset()


def test_demo_covers_balance_forecast_search_repeat_and_payment_branches() -> None:
    previous = {
        "answer": "Предыдущий ответ",
        "trace": [{"operation": "GET /balance"}],
        "sources": [demo.TRANSACTIONS[0]],
        "forecast": {"currency": "BYN"},
    }
    assert demo.run_demo("почему так?", 3000, previous)["status"] == "answered"
    assert demo.run_demo("ошибка", 3000, None)["status"] == "failed"
    assert demo.run_demo("прогноз", 3000, None)["forecast"]["currency"] == "BYN"
    assert demo.run_demo("баланс", 3000, None)["bank_result"]["available"] == "3000.00"
    assert demo.run_demo("привет", 3000, None)["status"] == "clarify"
    assert demo.run_demo("найди агро", 3000, None)["choices"]
    assert demo.run_demo("найди операцию zzz", 3000, None)["status"] == "clarify"

    recipient = demo.TRANSACTIONS[0]["recipient"]
    found = demo.run_demo(f"найди операцию {recipient}", 3000, None)
    assert found["sources"][0]["recipient"] == recipient

    pending = demo.run_demo(
        "100 BYN",
        3000,
        {"pending_message": "оплати ООО «Агро-Плюс»"},
    )
    assert pending["status"] == "waiting_confirmation"

    repeated = demo.run_demo("повтори этому", 3000, {"sources": [demo.TRANSACTIONS[0]]})
    assert repeated["status"] == "waiting_confirmation"

    payment = demo.run_demo("оплати 100 BYN ООО «Агро-Плюс»", 3000, None)
    assert payment["payment"]["amount"] == "100.00"

    with_reserve = demo.run_demo(
        "оплати 100 BYN ООО «Агро-Плюс» минимум 500", 3000, None
    )
    assert with_reserve["payment"]["reserve"] == "500.00"

    assert demo.run_demo("оплати 0 BYN ООО «Агро-Плюс»", 3000, None)["status"] == "clarify"
    assert demo.run_demo("оплати ООО «Агро-Плюс»", 3000, None)["status"] == "clarify"
    assert demo.run_demo("оплати 5000 BYN ООО «Агро-Плюс»", 3000, None)["status"] == "failed"


def _png(width: int = 640, height: int = 480) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
    )


def _jpeg(width: int = 640, height: int = 480) -> bytes:
    return b"\xff\xd8\xff\xc0\x00\x11\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big")


def _docx_bytes(text: str) -> bytes:
    payload = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", payload)
    return buffer.getvalue()


def test_document_helpers_cover_text_docx_images_amounts_and_fields() -> None:
    assert document_utils._format_amount("1 234,50") == "1234.50"
    assert document_utils._image_size(_png(), ".png") == (640, 480)
    assert document_utils._image_size(_jpeg(), ".jpg") == (640, 480)
    assert document_utils._image_size(b"bad", ".png") == (0, 0)
    assert "Hello" in document_utils._docx(_docx_bytes("Hello"))

    fields = document_utils._fields(
        "Получатель: ООО Ромашка\nНазначение: Услуги\n"
        "Сумма: 1 234,50\nВалюта: бел. руб.\n"
    )
    assert fields["recipient"] == "ООО Ромашка"
    assert fields["amount"] == "1234.50"
    assert fields["currency"] == "BYN"

    dollars = document_utils._fields("Total: 10.00 USD\nPurpose: test\n")
    assert dollars["amount"] == "10.00"
    assert dollars["currency"] == "USD"

    rubles = document_utils._fields("Сумма: 10,00\nВалюта: рос. руб.\n")
    assert rubles["currency"] == "RUB"


def test_extract_and_ocr_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    assert document_utils._extract(b"hello", ".txt") == ("hello", "text")
    with pytest.raises(document_utils.DocumentError):
        document_utils._extract(b"not-pdf", ".pdf")

    monkeypatch.setattr(document_utils, "_run", lambda *args: "PDF text")
    assert document_utils._extract(b"%PDF-1.7", ".pdf") == ("PDF text", "text")

    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str) -> str:
        calls.append(args)
        return ""

    monkeypatch.setattr(document_utils, "_run", fake_run)
    monkeypatch.setattr(document_utils, "_ocr", lambda path: "OCR text")
    assert document_utils._extract(b"%PDF-1.7", ".pdf") == ("OCR text", "ocr")
    assert calls[-1][0] == "pdftoppm"


def test_ocr_requires_key_and_parses_provider_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    image = tmp_path / "invoice.png"
    image.write_bytes(_png())
    monkeypatch.setenv("OPENROUTER_API_KEY", "")
    with pytest.raises(document_utils.DocumentError):
        document_utils._ocr(image)

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    real_client = httpx.Client

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self._client = real_client(transport=httpx.MockTransport(lambda request: httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Recognized text"}}]},
            )))

        def __enter__(self):
            return self._client

        def __exit__(self, *args):
            self._client.close()
            return False

    monkeypatch.setattr(document_utils.httpx, "Client", FakeClient)
    assert document_utils._ocr(image) == "Recognized text"


def test_recognize_document_validation_and_success(monkeypatch: pytest.MonkeyPatch) -> None:
    assert document_utils.recognize_document("invoice.txt", "Получатель: ООО Ромашка\nСумма: 100.00 BYN\n".encode())["fields"]["amount"] == "100.00"
    with pytest.raises(document_utils.DocumentError):
        document_utils.recognize_document("invoice.exe", b"data")
    with pytest.raises(document_utils.DocumentError):
        document_utils.recognize_document("empty.txt", b"")
    with pytest.raises(document_utils.DocumentError):
        document_utils.recognize_document("bad.docx", b"not-a-zip")

    monkeypatch.setattr(document_utils, "_ocr", lambda path: "OCR text")
    image = document_utils.recognize_document("invoice.png", _png())
    assert image["method"] == "ocr"
    assert image["text"] == "OCR text"


@pytest.mark.skipif(not os.getenv("WEB_TEST_DB_URL"), reason="Set WEB_TEST_DB_URL")
def test_postgres_store_full_lifecycle() -> None:
    dsn = os.environ["WEB_TEST_DB_URL"]
    schema = f"web_test_{uuid4().hex}"
    identifier = sql.Identifier(schema)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
        separator = "&" if "?" in dsn else "?"
        isolated = f"{dsn}{separator}options={quote_plus(f'-csearch_path={schema}')}"
        try:
            store = PostgresWebStore(isolated)
            store.open()
            try:
                assert normalize_pg_dsn(isolated) == isolated
                store.ping()
                assert store.get_session(None) is None
                store.create_session(
                    "sid", "actor", "client", 1, "csrf", "owner", "token", time.time() + 60
                )
                assert store.get_session("sid")["owner_id"] == "owner"
                store.update_session_balance("sid", "2500.00")
                store.set_session_can_sign("sid", 0)
                store.expire_session("sid", time.time() + 10)
                assert store.get_session("sid")["balance"] == "2500.00"

                data = {"payment": {"id": "pay-1", "version": 1}, "answer": "ok"}
                store.insert_run("run-1", "owner", "key-1", 1, "trace-1", data)
                assert store.get_run_by_key("owner", "key-1")["id"] == "run-1"
                assert store.get_owned_run("owner", "run-1")["id"] == "run-1"
                assert store.get_run_by_trace("run-1", "trace-1")["id"] == "run-1"
                assert store.list_runs("owner")[0]["id"] == "run-1"
                store.update_run("run-1", data | {"answer": "updated"})
                store.set_run_snapshot("run-1", 3, data | {"answer": "snapshot"})
                found = store.find_payment("owner", "pay-1")
                assert found is not None and found[2]["id"] == "pay-1"
                assert store.find_payment("owner", "missing") is None

                store.upsert_challenge("pay-1", "actor", 1, "token", time.time() + 60)
                assert store.get_challenge("pay-1", "actor")["token"] == "token"
                store.delete_challenges("pay-1")
                assert store.get_challenge("pay-1", "actor") is None

                store.upsert_decision("pay-1", 1, {"bank_status": "ok"})
                assert store.get_decision("pay-1", 1)["outcome"]
                store.delete_decision("pay-1", 1)
                assert store.get_decision("pay-1", 1) is None

                store.insert_outbox("event-1", "{}")
                store.insert_outbox("event-1", "{}")
                assert store.list_outbox()[0]["id"] == "event-1"
                store.delete_outbox("event-1")
                assert store.list_outbox() == []
                store.delete_session("sid")
                assert store.get_session("sid") is None
            finally:
                store.close()
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))


def _payment_run(client: TestClient, csrf: str, key: str) -> dict:
    response = client.post(
        "/chat",
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": key},
        json={"message": "оплати 100 BYN ООО «Агро-Плюс»"},
    )
    assert response.status_code == 202
    run = client.get(f"/runs/{response.json()['run_id']}").json()
    assert run["status"] == "waiting_confirmation"
    return run


def test_demo_payment_edit_challenge_confirm_cancel_and_speech() -> None:
    web_app.limiter.reset()
    client = TestClient(app)
    csrf = client.get("/session").json()["csrf"]

    run = _payment_run(client, csrf, "coverage-pay-1")
    payment = run["payment"]
    assert client.get("/runs").status_code == 200
    assert client.get("/health/ready").status_code == 200

    edited = client.patch(
        f"/payments/{payment['id']}",
        headers={"X-CSRF-Token": csrf},
        json={"version": payment["version"], "purpose": "Новое назначение"},
    )
    assert edited.status_code == 200
    run = client.get(f"/runs/{run['run_id']}").json()
    payment = run["payment"]
    assert payment["version"] == 2
    assert payment["purpose"] == "Новое назначение"

    challenge = client.post(
        f"/payments/{payment['id']}/challenge",
        headers={"X-CSRF-Token": csrf},
        json={"version": 2},
    )
    assert challenge.status_code == 200
    token = challenge.json()["token"]
    wrong = client.post(
        f"/payments/{payment['id']}/confirm",
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": "coverage-wrong"},
        json={"version": 2, "token": token, "code": "000000"},
    )
    assert wrong.status_code == 422

    challenge = client.post(
        f"/payments/{payment['id']}/challenge",
        headers={"X-CSRF-Token": csrf},
        json={"version": 2},
    )
    confirmed = client.post(
        f"/payments/{payment['id']}/confirm",
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": "coverage-confirm"},
        json={"version": 2, "token": challenge.json()["token"], "code": "420156"},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["bank_status"]
    assert client.get(f"/runs/{run['run_id']}").json()["status"] == "complete"

    with client.stream("GET", f"/runs/{run['run_id']}/events") as stream:
        assert stream.status_code == 200
        assert "retry:" in next(stream.iter_lines())

    real_async_client = httpx.AsyncClient

    class SpeechClient:
        def __init__(self, *args, **kwargs):
            self.client = real_async_client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200, content=b"audio", headers={"content-type": "audio/mpeg"}
                    )
                )
            )

        async def __aenter__(self):
            return self.client

        async def __aexit__(self, *args):
            await self.client.aclose()
            return False

    with patch("backend.app.httpx.AsyncClient", SpeechClient):
        speech = client.get(f"/runs/{run['run_id']}/speech")
    assert speech.status_code == 200
    assert speech.content == b"audio"

    second = _payment_run(client, csrf, "coverage-pay-2")
    cancelled = client.post(
        f"/payments/{second['payment']['id']}/cancel",
        headers={"X-CSRF-Token": csrf},
        json={"version": 1},
    )
    assert cancelled.status_code == 200
    assert client.get(f"/runs/{second['run_id']}").json()["status"] == "cancelled"

    assert client.post(
        "/api/documents/recognize",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("unsupported.exe", b"data", "application/octet-stream")},
    ).status_code == 422
    assert client.post(
        "/api/documents/recognize",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("empty.txt", b"", "text/plain")},
    ).status_code == 422
    assert client.post("/chat", json={"message": ""}).status_code == 422
    assert client.get("/runs/missing").status_code == 404


def test_session_gateway_and_bearer_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    web_app.BROKERS = "kafka:9092"
    monkeypatch.setenv("BBAGENT_GATEWAY_SECRET", "gateway-secret")
    gateway = TestClient(app)
    response = gateway.get(
        "/session",
        headers={
            "x-gateway-secret": "gateway-secret",
            "x-actor-id": "100",
            "x-client-id": "200",
            "x-can-sign": "true",
        },
    )
    assert response.status_code == 200
    assert response.json()["can_sign"] is True

    monkeypatch.setattr(web_app, "PROFILE_URL", "http://profile.test")
    monkeypatch.setattr(
        web_app,
        "_resolve_profile_bearer",
        AsyncMock(return_value=("owner", "100", "200", True)),
    )
    bearer = TestClient(app)
    response = bearer.get("/session", headers={"Authorization": "Bearer token"})
    assert response.status_code == 200
    assert response.json()["can_sign"] is True


def test_auth_helpers_cover_error_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    assert web_app._extract_bearer(None) is None
    assert web_app._extract_bearer("Basic token") is None
    assert web_app._extract_bearer("Bearer  token ") == "token"
    assert web_app._jwt_claims("not-a-jwt") == {}
    assert web_app._jwt_claims("a.invalid.b") == {}

    monkeypatch.delenv("BBAGENT_KEYCLOAK_TOKEN_URL", raising=False)
    monkeypatch.delenv("BBAGENT_KEYCLOAK_CLIENT_ID", raising=False)
    with pytest.raises(web_app.HTTPException) as missing:
        asyncio.run(web_app._exchange_keycloak_token({}))
    assert missing.value.status_code == 503

    class FakeClient:
        def __init__(self, status: int, payload):
            self.status = status
            self.payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return httpx.Response(self.status, json=self.payload)

        async def get(self, *args, **kwargs):
            return httpx.Response(self.status, json=self.payload)

    monkeypatch.setenv("BBAGENT_KEYCLOAK_TOKEN_URL", "https://id.test/token")
    monkeypatch.setenv("BBAGENT_KEYCLOAK_CLIENT_ID", "client")
    monkeypatch.setattr(web_app, "PROFILE_URL", "http://profile.test")
    monkeypatch.setattr(web_app.httpx, "AsyncClient", lambda **kwargs: FakeClient(401, {}))
    with pytest.raises(web_app.HTTPException) as unauthorized:
        asyncio.run(web_app._exchange_keycloak_token({}))
    assert unauthorized.value.status_code == 401

    monkeypatch.setattr(web_app.httpx, "AsyncClient", lambda **kwargs: FakeClient(200, {}))
    with pytest.raises(web_app.HTTPException) as invalid:
        asyncio.run(web_app._exchange_keycloak_token({}))
    assert invalid.value.status_code == 401

    monkeypatch.setattr(web_app.httpx, "AsyncClient", lambda **kwargs: FakeClient(200, {"sub": "user"}))
    with pytest.raises(web_app.HTTPException) as missing_sub:
        asyncio.run(web_app._resolve_profile_bearer("token"))
    assert missing_sub.value.status_code == 401

    monkeypatch.setattr(web_app.httpx, "AsyncClient", lambda **kwargs: FakeClient(503, {}))
    with pytest.raises(web_app.HTTPException) as unavailable:
        asyncio.run(web_app._resolve_profile_bearer("token"))
    assert unavailable.value.status_code == 503

    token = _jwt(
        {
            "bank_user_id": "100",
            "bank_client_id": "200",
            "realm_access": {"roles": ["CLIENT_ADMIN"]},
        }
    )
    monkeypatch.setattr(web_app.httpx, "AsyncClient", lambda **kwargs: FakeClient(200, {"sub": "owner"}))
    assert asyncio.run(web_app._resolve_profile_bearer(token)) == ("owner", "100", "200", True)

    monkeypatch.setattr(web_app.httpx, "AsyncClient", lambda **kwargs: FakeClient(500, {}))
    with pytest.raises(web_app.HTTPException) as exchange_server:
        asyncio.run(web_app._exchange_keycloak_token({}))
    assert exchange_server.value.status_code == 503

    monkeypatch.setattr(web_app.httpx, "AsyncClient", lambda **kwargs: FakeClient(200, {"access_token": "token"}))
    assert asyncio.run(web_app._exchange_keycloak_token({})) == "token"

    monkeypatch.setattr(web_app.httpx, "AsyncClient", lambda **kwargs: FakeClient(200, {}))
    with pytest.raises(web_app.HTTPException) as exchange_invalid:
        asyncio.run(web_app._exchange_keycloak_token({}))
    assert exchange_invalid.value.status_code == 401


def _jwt(payload: dict) -> str:
    import base64

    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()
    return f"header.{encoded}.signature"


def test_bank_helpers_and_cookie_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    assert web_app._extract_bank_error(httpx.Response(422, json={"error": {"message": "bad"}}), "x") == "bad"
    assert web_app._extract_bank_error(httpx.Response(422, json={"code": "C", "message": "m"}), "x") == "m"
    assert web_app._extract_bank_error(httpx.Response(422, json={"detail": "d"}), "x") == "d"
    assert web_app._extract_bank_error(httpx.Response(422, text="not-json"), "x") == "x"

    doc = {"attributes": [{"enumName": "DOCUMENT_DATE", "value": "01.01.2026"}]}
    assert web_app._doc_attr(doc, "DOCUMENT_DATE") == "01.01.2026"
    assert web_app._doc_attr({"attributes": []}, "DOCUMENT_DATE") is None
    assert web_app._is_unsigned_bank_doc({"status": {"id": 17010}})
    assert web_app._is_unsigned_bank_doc({"status": "DRAFT"})
    assert not web_app._is_unsigned_bank_doc({"status": {"id": 17020}})

    outcome = web_app._extract_sign_outcome(
        {
            "status": {"id": 17020, "name": "Принят банком"},
            "signed_at": "2026-01-01T00:00:00Z",
            "account_balance_after": "100.00",
        },
        "decision",
    )
    assert outcome["bank_status"] == "Принят банком"
    assert outcome["balance"] == "100.00"

    monkeypatch.setattr(web_app, "BANK_URL", "")
    monkeypatch.delenv("BBAGENT_BANK_OTP_URL", raising=False)
    monkeypatch.delenv("BBAGENT_OTP_URL", raising=False)
    with pytest.raises(web_app.HTTPException) as missing_otp:
        web_app._resolve_otp_target("1", "2")
    assert missing_otp.value.status_code == 503
    monkeypatch.setenv(
        "BBAGENT_BANK_OTP_URL",
        "http://bank/api/v1/clients/{client_id}/documents/{document_id}/otp",
    )
    url, is_bank = web_app._resolve_otp_target("1", "2")
    assert url.endswith("/otp") and is_bank

    assert web_app._parse_int_id("10", "bad") == 10
    with pytest.raises(web_app.HTTPException):
        web_app._parse_int_id("x", "bad")
    with pytest.raises(web_app.HTTPException):
        web_app.sign_permission({"can_sign": 0})
    with pytest.raises(web_app.HTTPException):
        web_app.eligible({"status": "complete"}, {"version": 1}, 1)

    https_request = type("Req", (), {"url": type("Url", (), {"scheme": "https"})()})()
    monkeypatch.delenv("BBAGENT_COOKIE_SECURE", raising=False)
    assert web_app._cookie_secure(https_request) is True
    monkeypatch.setenv("BBAGENT_COOKIE_SECURE", "false")
    assert web_app._cookie_secure(https_request) is False

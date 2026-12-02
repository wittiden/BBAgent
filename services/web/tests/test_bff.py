import base64
import hashlib
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, quote_plus, urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql

os.environ["BBAGENT_DB_URL"] = "memory://"
os.environ.pop("BBAGENT_KAFKA", None)

import backend.app as web_app
import backend.documents as documents
from backend.app import (
    BANK_TIMEOUT,
    OTP_SMS_TIMEOUT,
    PROFILE_TIMEOUT,
    STORE,
    app,
    mask_pii,
    normalize_run_updated,
)
from backend.db import PG_SCHEMA_SQL, PostgresWebStore, normalize_pg_dsn


def test_bank_signature_rejection_surfaces_the_bank_message():
    response = httpx.Response(422, json={
        "status": 422, "error": "Unprocessable Entity", "code": "INVALID_OTP",
        "message": "Неверный одноразовый код",
    })
    assert web_app._extract_bank_error(response, "Проверьте полномочия") == "Неверный одноразовый код"


def test_redirect_login_requires_state_uses_pkce_and_issues_secure_cookie(monkeypatch):
    monkeypatch.setattr(web_app, "OIDC_AUTH_URL", "https://id.example.test/oidc/auth")
    monkeypatch.setattr(web_app, "OIDC_REDIRECT_URI", "https://app.example.test/auth/callback")
    monkeypatch.setattr(web_app, "COOKIE", "__Host-bbagent_bank")
    monkeypatch.setenv("BBAGENT_KEYCLOAK_CLIENT_ID", "bbagent")
    exchange = AsyncMock(return_value="local-test-access-token")
    monkeypatch.setattr(web_app, "_exchange_keycloak_token", exchange)
    monkeypatch.setattr(
        web_app, "_resolve_profile_bearer", AsyncMock(return_value=("owner", "2", "3", True))
    )
    web_app.limiter.reset()
    client = TestClient(app, base_url="https://app.example.test", follow_redirects=False)
    start = client.get("/auth/start")
    assert start.status_code == 303
    params = parse_qs(urlsplit(start.headers["location"]).query)
    state, verifier = client.cookies[web_app.OIDC_COOKIE].split(".")
    assert params["state"] == [state]
    assert params["code_challenge_method"] == ["S256"]
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert params["code_challenge"] == [expected.decode()]
    assert client.get("/auth/callback", params={"state": "unrelated", "code": "code"}).status_code == 400
    exchange.assert_not_awaited()
    result = client.get("/auth/callback", params={"state": state, "code": "code"})
    assert result.status_code == 303
    assert result.headers["cache-control"] == "no-store"
    exchange.assert_awaited_once_with({
        "grant_type": "authorization_code", "redirect_uri": "https://app.example.test/auth/callback",
        "code": "code", "code_verifier": verifier,
    })
    assert web_app.OIDC_COOKIE not in client.cookies
    assert STORE.get_session(client.cookies["__Host-bbagent_bank"])["owner_id"] == "owner"
    assert client.post("/auth/login", json={"username": "u", "password": "p"}).status_code == 405


def test_postgres_session_survives_store_restart():
    dsn = os.getenv("WEB_TEST_DB_URL")
    if not dsn:
        pytest.skip("Set WEB_TEST_DB_URL to run the PostgreSQL integration test")
    schema = f"web_test_{uuid4().hex}"
    identifier = sql.Identifier(schema)
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
        separator = "&" if "?" in dsn else "?"
        isolated = f"{dsn}{separator}options={quote_plus(f'-csearch_path={schema}')}"
        try:
            store = PostgresWebStore(isolated)
            try:
                store.open()
                store.create_session(
                    "session-id", "actor-1", "client-1", 1, "csrf", "owner-1", None, time.time() + 60
                )
            finally:
                store.close()
            restarted = PostgresWebStore(isolated)
            try:
                restarted.open()
                assert restarted.get_session("session-id")["owner_id"] == "owner-1"
                assert restarted.get_session("unrelated-session") is None
            finally:
                restarted.close()
        finally:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))


@pytest.fixture(autouse=True)
def _reset_env_and_db():
    orig_brokers = web_app.BROKERS
    orig_bank = web_app.BANK_URL
    yield
    web_app.BROKERS = orig_brokers
    web_app.BANK_URL = orig_bank
    os.environ.pop("BBAGENT_BANK_OTP_URL", None)


def _create_kafka_draft(client: TestClient, csrf: str, key: str = "draft-1", payment_id: str = "p-1001", doc_id: str = "1001"):
    res = client.post(
        "/chat",
        headers={"X-CSRF-Token": csrf, "Idempotency-Key": key},
        json={"message": "Заплати ООО Ромашка 100 BYN"},
    )
    assert res.status_code == 202
    run_id = res.json()["run_id"]
    row = STORE.get_owned_run(STORE.get_session(client.cookies["bbagent"])["id"], run_id)
    assert row is not None
    data = normalize_run_updated(
        json.loads(row["data"]),
        {
            "version": 2,
            "state": "WAITING_CONFIRMATION",
            "card": {
                "payment_id": payment_id,
                "document_id": doc_id,
                "draft_version": 1,
                "recipient": "ООО Ромашка",
                "account_id": "BY00UNBS30120000000000000000",
                "purpose": "Оплата услуг",
                "amount": "100.00",
                "currency": "BYN",
                "fee": "0.00",
                "total": "100.00",
                "min_balance": "500.00",
            },
        },
    )
    STORE.set_run_snapshot(run_id, 2, data)
    return run_id


def test_session_expiry_and_timeouts():
    assert BANK_TIMEOUT == 3.0
    assert PROFILE_TIMEOUT == 3.0
    client = TestClient(app)
    res = client.get("/session")
    assert res.status_code == 200
    sid = client.cookies["bbagent"]
    row = STORE.get_session(sid)
    assert row is not None and row["expires_at"] > time.time()

    STORE.expire_session(sid, time.time() - 10)
    assert client.get("/runs").status_code == 401
    assert STORE.get_session(sid) is None


def test_profile_requires_a_session():
    client = TestClient(app)
    assert client.get("/profile").status_code == 401


def test_profile_returns_demo_identity_and_optional_password(monkeypatch):
    monkeypatch.setattr(web_app, "BROKERS", "")
    monkeypatch.setattr(web_app, "SHOW_DEMO_CREDENTIALS", True)
    monkeypatch.setattr(web_app, "DEMO_PASSWORD", "demo-pass")
    client = TestClient(app)
    assert client.get("/session").status_code == 200

    response = client.get("/profile")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "name": "Демо-клиент",
        "username": "demo",
        "phone": None,
        "password": None,
        "can_sign": True,
    }


def test_profile_reads_name_and_phone_from_profile_service(monkeypatch):
    client = TestClient(app)
    sid = "profile-session"
    STORE.create_session(sid, "10", "20", 1, "csrf", "10", "user-token", time.time() + 3600)
    client.cookies.set("bbagent", sid)
    monkeypatch.setattr(web_app, "BROKERS", "kafka:9092")
    monkeypatch.setattr(web_app, "PROFILE_URL", "http://profile:8000")
    monkeypatch.setattr(web_app, "SHOW_DEMO_CREDENTIALS", True)
    monkeypatch.setattr(web_app, "DEMO_PASSWORD", "demo-pass")

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            request = httpx.Request("GET", url)
            assert headers["Authorization"] == "Bearer user-token"
            return httpx.Response(
                200,
                json={
                    "preferred_username": "accountant",
                    "name": "Александр Васин",
                    "phone": "+375295576128",
                },
                request=request,
            )

    with patch("backend.app.httpx.AsyncClient", MockClient):
        response = client.get("/profile")

    assert response.status_code == 200
    assert response.json() == {
        "name": "Александр Васин",
        "username": "accountant",
        "phone": "+375295576128",
        "password": "demo-pass",
        "can_sign": True,
    }


def test_challenge_returns_mock_code_and_actual_ttl(monkeypatch):
    client = TestClient(app)
    csrf = client.get("/session").json()["csrf"]
    sid = client.cookies["bbagent"]
    STORE.set_session_actor_client(sid, "10", "20", 1)
    monkeypatch.setattr(web_app, "BROKERS", "kafka:9092")
    monkeypatch.setattr(web_app, "BANK_URL", "http://bank:8000")
    monkeypatch.setattr(web_app, "SHOW_MOCK_OTP", True)
    monkeypatch.setattr(web_app, "MOCK_OTP_CODE", "0000")
    _create_kafka_draft(client, csrf, key="mock-otp-draft", payment_id="p-mock-otp", doc_id="2001")
    expires_at = (datetime.now(UTC) + timedelta(seconds=120)).isoformat()

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            request = httpx.Request("POST", url)
            if url.endswith("/otp"):
                return httpx.Response(
                    201,
                    json={"challengeId": "c-mock", "expiresAt": expires_at},
                    request=request,
                )
            raise AssertionError(f"Unexpected POST {url}")

    with patch("backend.app.httpx.AsyncClient", MockClient):
        response = client.post(
            "/payments/p-mock-otp/challenge",
            headers={"X-CSRF-Token": csrf},
            json={"version": 1},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["mock_code"] == "0000"
    assert 100 <= body["expires_in"] <= 120


def test_confirm_timeout_before_sign_allows_retry_and_new_challenge():
    client = TestClient(app)
    csrf = client.get("/session").json()["csrf"]
    sid = client.cookies["bbagent"]
    STORE.set_session_actor_client(sid, "10", "20", 1)

    web_app.BROKERS = "kafka:9092"
    web_app.BANK_URL = "http://bank:8000"
    _create_kafka_draft(client, csrf, key="timeout-draft-1", payment_id="p-timeout-1", doc_id="1001")

    seen_headers = []
    seen_timeouts = []

    class MockClient:
        def __init__(self, *args, **kwargs):
            self.timeout = kwargs.get("timeout")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            seen_headers.append((url, headers))
            seen_timeouts.append((url, self.timeout))
            req = httpx.Request("POST", url)
            if url.endswith("/otp"):
                return httpx.Response(201, json={"challengeId": "c1"}, request=req)
            if url.endswith("/sign"):
                if len([u for u, _ in seen_headers if u.endswith("/sign")]) == 1:
                    raise httpx.ReadTimeout("bank timeout", request=req)
                return httpx.Response(
                    200,
                    json={
                        "id": 1001,
                        "status": {"id": 17020, "name": "Принят банком"},
                        "attributes": [
                            {"enumName": "DOCUMENT_DATE", "value": "01.12.2026"},
                            {"enumName": "COMMON_COLUMNS_DATE_RECEIVED", "value": "01.12.2026 12:00:00"},
                        ],
                    },
                    request=req,
                )
            raise AssertionError(f"Unexpected POST {url}")

        async def get(self, url, headers=None):
            seen_headers.append((url, headers))
            req = httpx.Request("GET", url)
            return httpx.Response(
                200,
                json={"id": 1001, "status": {"id": 17010, "name": "Готов к подписанию"}},
                request=req,
            )

    with patch("backend.app.httpx.AsyncClient", MockClient):
        ch = client.post(
            "/payments/p-timeout-1/challenge",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "otp-req-1", "X-Request-ID": "11111111-1111-1111-1111-111111111111"},
            json={"version": 1},
        )
        assert ch.status_code == 200
        token = ch.json()["token"]

        # First /confirm times out before /sign completes; GET sees 17010 (unsigned) -> 504, not locked pending
        first = client.post(
            "/payments/p-timeout-1/confirm",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "sign-req-1"},
            json={"version": 1, "token": token, "code": "4201"},
        )
        assert first.status_code == 504

        # Retry /confirm with same token & code succeeds, and does NOT substitute now() for missing signed_at
        second = client.post(
            "/payments/p-timeout-1/confirm",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "sign-req-1"},
            json={"version": 1, "token": token, "code": "4201"},
        )
        assert second.status_code == 200
        outcome = second.json()
        assert outcome["bank_status"] == "Принят банком"
        assert "signed_at" not in outcome
        assert outcome["document_date"] == "01.12.2026"
        assert outcome["bank_accepted_at"] == "01.12.2026 12:00:00"
        assert outcome["confirmed_at"]

    otp_headers = next(h for u, h in seen_headers if u.endswith("/otp"))
    assert otp_headers["X-Idempotency-Key"] == "otp-req-1"
    assert otp_headers["X-Request-ID"] == "11111111-1111-1111-1111-111111111111"
    otp_timeout = next(t for u, t in seen_timeouts if u.endswith("/otp"))
    assert otp_timeout == OTP_SMS_TIMEOUT
    assert otp_timeout > BANK_TIMEOUT
    sign_headers = next(h for u, h in seen_headers if u.endswith("/sign"))
    assert sign_headers["X-Idempotency-Key"] == "sign-req-1"
    assert "X-Request-ID" in sign_headers


def test_confirm_timeout_after_sign_returns_actual_status():
    client = TestClient(app)
    csrf = client.get("/session").json()["csrf"]
    sid = client.cookies["bbagent"]
    STORE.set_session_actor_client(sid, "10", "20", 1)

    web_app.BROKERS = "kafka:9092"
    web_app.BANK_URL = "http://bank:8000"
    _create_kafka_draft(client, csrf, key="timeout-draft-2", payment_id="p-timeout-2", doc_id="1002")

    class MockClientAlreadySigned:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            req = httpx.Request("POST", url)
            if url.endswith("/otp"):
                return httpx.Response(201, json={"challengeId": "c2"}, request=req)
            if url.endswith("/sign"):
                raise httpx.ReadTimeout("timeout after sign", request=req)
            raise AssertionError(f"Unexpected POST {url}")

        async def get(self, url, headers=None):
            req = httpx.Request("GET", url)
            return httpx.Response(
                200,
                json={"id": 1002, "status": {"id": 17020, "name": "Принят банком"}, "signed_at": "2026-12-01T10:05:00Z"},
                request=req,
            )

    with patch("backend.app.httpx.AsyncClient", MockClientAlreadySigned):
        token = client.post("/payments/p-timeout-2/challenge", headers={"X-CSRF-Token": csrf}, json={"version": 1}).json()["token"]
        res = client.post(
            "/payments/p-timeout-2/confirm",
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": "sign-req-2"},
            json={"version": 1, "token": token, "code": "4201"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["bank_status"] == "Принят банком"
        assert body["signed_at"] == "2026-12-01T10:05:00Z"


def test_normalize_run_updated_structured_fields():
    current = {"message": "Заплати", "status": "working", "answer": "Обрабатываем…"}
    updated = normalize_run_updated(
        current,
        {
            "version": 3,
            "state": "WAITING_CLARIFICATION",
            "answer": "Выберите получателя",
            "choices": [{"id": "cp-1", "label": "ООО Агро", "message": "Выбери ООО Агро"}],
            "sources": [{"id": "op-1", "type": "document", "label": "Платёж #1", "step_id": "s1", "operation": "search"}],
            "forecast": {
                "currency": "BYN", "balance": "1000.00", "incoming": "0.00", "outgoing": "700.00",
                "expected": "300.00", "horizon": "до 04.12.2026", "balance_date": "03.12.2026",
                "target_date": "04.12.2026", "assumptions": ["Аренда 700 BYN"], "gaps": [], "sources": ["tx-1"],
            },
            "trace": [{"step_id": "s1", "operation": "search", "outcome": "OK", "status": "done", "at": "2026-12-01T10:00:00Z"}],
            "plan": [{"id": "search", "label": "Найти операции", "status": "completed"}],
            "audit": [{"at": "2026-12-01T10:00:00Z", "actor": "agent", "action": "AgentDecision:bank_read"}],
            "next_step": "Уточните контрагента",
        },
    )
    assert updated["choices"][0]["id"] == "cp-1"
    assert updated["sources"][0]["step_id"] == "s1"
    assert updated["forecast"]["target_date"] == "04.12.2026"
    assert updated["trace"][0]["step_id"] == "s1"
    assert updated["plan"][0]["status"] == "completed"
    assert updated["audit"][0]["action"] == "AgentDecision:bank_read"
    assert updated["next_step"] == "Уточните контрагента"


def test_payment_signature_trace_survives_bank_snapshots():
    signature = {"operation": "POST /sign", "decision_id": "approval-1", "outcome": "Принят банком"}
    upstream = {"operation": "bank_read:get_payment", "outcome": "SETTLED"}
    current = {"payment": {"id": "p1"}, "trace": [signature]}
    snapshot = {"version": 3, "payment": {"id": "p1"}, "trace": [upstream]}

    settled = normalize_run_updated(current, snapshot)
    credited = normalize_run_updated(settled, snapshot | {"version": 4})
    assert credited["trace"] == [upstream, signature]
    assert normalize_run_updated(
        credited, snapshot | {"version": 5, "trace": [upstream, signature]}
    )["trace"] == [upstream, signature]
    assert normalize_run_updated(
        credited, snapshot | {"version": 6, "payment": {"id": "p2"}}
    )["trace"] == [upstream]


def test_run_stages_survive_collapsed_snapshots_without_duplicate_updates():
    current = {"status": "working", "stages": [{"code": "working", "at": None}]}
    for version, (state, activity) in enumerate((
        ("RUNNING", "assistant"),
        ("RUNNING", "bank"),
        ("RUNNING", None),
        ("RUNNING", "assistant"),
        ("COMPLETED", None),
    ), 1):
        current = normalize_run_updated(current, {"version": version, "state": state, "activity": activity})
    assert [stage["code"] for stage in current["stages"]] == ["working", "assistant", "bank", "assistant", "complete"]
    assert "activity" not in current


def test_security_headers_and_pii_masking():
    client = TestClient(app)
    res = client.get("/health")
    assert res.status_code == 200
    assert res.headers["x-frame-options"] == "DENY"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["referrer-policy"] == "no-referrer"
    assert "strict-transport-security" in res.headers
    assert "default-src 'self'" in res.headers["content-security-policy"]

    masked = mask_pii("IBAN BY00UNBS30120000000000000000 УНП 191234567 тел +375 29 123-45-67")
    assert "3012000000000000" not in masked
    assert "191234567" not in masked
    assert "123-45-67" not in masked


def test_document_recognition_requires_csrf_and_extracts_labeled_payment_fields():
    client = TestClient(app)
    csrf = client.get("/session").json()["csrf"]
    payload = (
        "Получатель: ООО Ромашка\nСумма: 100 BYN\n"
        "Итого к оплате: 123,50 BYN\nНазначение: Услуги\n"
    ).encode()
    file = {"file": ("invoice.txt", payload, "text/plain")}
    assert client.post("/api/documents/recognize", files=file).status_code == 403
    response = client.post("/api/documents/recognize", files=file, headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200
    assert response.json()["fields"] == {
        "recipient": "ООО Ромашка", "amount": "123.50", "currency": "BYN", "purpose": "Услуги",
    }
    assert client.get("/runs").json() == []


def test_document_recognition_extracts_docx_tables_multiline_and_freeform():
    import io
    from zipfile import ZipFile

    client = TestClient(app, client=("docx-table-test", 50000))
    headers = {"X-CSRF-Token": client.get("/session").json()["csrf"]}

    word_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    document_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <w:document xmlns:w="{word_ns}">
      <w:body>
        <w:tbl>
          <w:tr>
            <w:tc><w:p><w:r><w:t>Получатель</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>ООО «Бета и Гамма»</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:tc><w:p><w:r><w:t>Итого к оплате</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>1 500,00 бел. руб. (без НДС)</w:t></w:r></w:p></w:tc>
          </w:tr>
          <w:tr>
            <w:tc><w:p><w:r><w:t>Назначение платежа</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>Оплата за услуги</w:t><w:tab/><w:t>по договору 12</w:t></w:r></w:p></w:tc>
          </w:tr>
        </w:tbl>
      </w:body>
    </w:document>""".encode("utf-8")
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", document_xml)

    docx_resp = client.post(
        "/api/documents/recognize",
        headers=headers,
        files={"file": ("invoice.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert docx_resp.status_code == 200
    assert docx_resp.json()["fields"] == {
        "recipient": "ООО «Бета и Гамма»",
        "amount": "1500.00",
        "currency": "BYN",
        "purpose": "Оплата за услуги по договору 12",
    }

    freeform = "Прошу оплатить ООО Ромашка 2 350,50 BYN за аренду офиса за декабрь".encode("utf-8")
    free_resp = client.post(
        "/api/documents/recognize",
        headers=headers,
        files={"file": ("note.txt", freeform, "text/plain")},
    )
    assert free_resp.status_code == 200
    assert free_resp.json()["fields"] == {
        "recipient": "ООО Ромашка",
        "amount": "2350.50",
        "currency": "BYN",
        "purpose": "за аренду офиса за декабрь",
    }


def test_document_recognition_reads_columns_and_leaves_invalid_amount_blank():
    payload = (
        "Получатель:\nВалюта: BYN    Сумма: 125,999 BYN\n"
        "Назначение:\nОплата по договору 12"
    ).encode()

    assert documents.recognize_document("invoice.txt", payload)["fields"] == {
        "purpose": "Оплата по договору 12", "currency": "BYN",
    }


def test_pdf_recognition_combines_text_and_scanned_pages(monkeypatch):
    def run(command, *args):
        if command == "pdftotext":
            return "Получатель: ООО Север\n\f\n\fСтраница 3\n\f"
        if command == "pdfimages":
            return "3 0 image 1200 480 rgb 3 8 jpeg no 12 0 300 300 402K 12%"
        assert command == "pdftoppm"
        assert args[1] == args[3]
        Path(args[-1] + ".png").write_text(args[1], encoding="utf-8")
        return ""

    def ocr(path):
        page = path.read_text(encoding="utf-8")
        if page == "2":
            raise documents.DocumentError("Текст не найден")
        assert page == "3"
        return "Сумма: 1250,00 BYN\nНазначение: Услуги"

    monkeypatch.setattr(documents, "_run", run)
    monkeypatch.setattr(documents, "_ocr", ocr)

    result = documents.recognize_document("invoice.pdf", b"%PDF-1.7")
    assert result["method"] == "ocr"
    assert result["fields"] == {
        "recipient": "ООО Север", "purpose": "Услуги", "amount": "1250.00", "currency": "BYN",
    }


def test_mx_recognition_validates_bank_examples_and_does_not_change_payment_status():
    client = TestClient(app)
    headers = {"X-CSRF-Token": client.get("/session").json()["csrf"]}
    examples = Path(__file__).resolve().parents[2] / "bank" / "examples"
    expected = {
        "pain.001.001.09": {"recipient": "ООО Бета и Гамма", "amount": "500000.00", "currency": "BYN"},
        "pacs.008.001.08": {"amount": "500000.00"},
        "pacs.002.001.10": {"status": "ACSC"},
        "pacs.004.001.09": {"amount": "500000.00", "reasons": ["AC04"]},
    }
    for version, fields in expected.items():
        payload = (examples / f"{version}.xml").read_bytes()
        response = client.post(
            "/api/documents/recognize", headers=headers, files={"file": (f"{version}.mx", payload, "application/xml")}
        )
        assert response.status_code == 200
        report = response.json()
        assert report["method"] == "mx"
        assert report["fields"] == {}
        assert report["mx"]["format"] == version
        assert len(report["mx"]["transactions"]) == 1
        assert report["mx"]["transactions"][0] | fields == report["mx"]["transactions"][0]
        assert report["mx"]["totals"] == (
            [] if version == "pacs.002.001.10" else [{"currency": "BYN", "amount": "500000.00"}]
        )

    report_bytes = (examples / "pacs.002.001.10.xml").read_bytes()
    for invalid in (
        report_bytes.replace(b"<GrpHdr>", b"<InvalidHeader>").replace(b"</GrpHdr>", b"</InvalidHeader>"),
        report_bytes.replace(b"<Document", b"<!DOCTYPE Document>\n<Document", 1),
        b"<Document/>",
    ):
        response = client.post(
            "/api/documents/recognize", headers=headers, files={"file": ("invalid.xml", invalid, "application/xml")}
        )
        assert response.status_code == 422
    assert client.get("/runs").json() == []


def test_mx_swift_envelope_currency_totals_and_count_warning():
    client = TestClient(app, client=("mx-swift-test", 50000))
    headers = {"X-CSRF-Token": client.get("/session").json()["csrf"]}
    examples = Path(__file__).resolve().parents[2] / "bank" / "examples"
    payload = (examples / "pain.001.001.09.xml").read_bytes().split(b"\n", 1)[1]
    start = payload.index(b"<CdtTrfTxInf>")
    end = payload.index(b"</CdtTrfTxInf>") + len(b"</CdtTrfTxInf>")
    second = payload[start:end].replace(b'Ccy="BYN">500000.00', b'Ccy="EUR">0.03')
    third = second.replace(b">0.03<", b">0.07<")
    mixed = payload[:end] + second + third + payload[end:]
    envelope = (
        b'<DataPDU xmlns="urn:swift:saa:xsd:saa.2.0"><Body>'
        b'<AppHdr xmlns="urn:iso:std:iso:20022:tech:xsd:head.001.001.02">'
        b'<MsgDefIdr>pain.001.001.09</MsgDefIdr></AppHdr>' + mixed + b'</Body></DataPDU>'
    )
    response = client.post(
        "/api/documents/recognize", headers=headers, files={"file": ("swift.xml", envelope, "application/xml")}
    )
    assert response.status_code == 200
    mx = response.json()["mx"]
    assert mx["amount_count"] == 3
    assert mx["totals"] == [{"currency": "BYN", "amount": "500000.00"}, {"currency": "EUR", "amount": "0.10"}]
    assert mx["warnings"] == ["В заголовке указано операций: 1. В файле найдено: 3."]
    mismatched = envelope.replace(b"<MsgDefIdr>pain.001.001.09", b"<MsgDefIdr>pacs.002.001.10")
    response = client.post(
        "/api/documents/recognize", headers=headers, files={"file": ("swift.xml", mismatched, "application/xml")}
    )
    assert response.status_code == 422
    assert client.get("/runs").json() == []


def test_voice_transcribe_validation_and_proxy():
    client = TestClient(app)
    csrf = client.get("/session").json()["csrf"]

    # Bad MIME type rejected
    bad_mime = client.post(
        "/api/voice/transcribe",
        headers={"X-CSRF-Token": csrf},
        files={"file": ("note.txt", b"hello", "text/plain")},
    )
    assert bad_mime.status_code == 422

    # Valid audio proxied to VOICE_URL
    class MockVoiceClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, files=None, headers=None):
            assert "X-Request-ID" in headers
            req = httpx.Request("POST", url)
            return httpx.Response(200, json={"text": "Проверь баланс", "language": "ru", "duration_ms": 840}, request=req)

    with patch("backend.app.httpx.AsyncClient", MockVoiceClient):
        ok = client.post(
            "/api/voice/transcribe",
            headers={"X-CSRF-Token": csrf, "X-BBAgent-Audio-Scope": "synthetic-smoke"},
            files={"file": ("voice.webm", b"\x1a\x45\xdf\xa3audio", "audio/webm")},
        )
        assert ok.status_code == 200
        assert ok.json() == {"text": "Проверь баланс", "language": "ru", "duration_ms": 840}

    def handle_stream(request):
        assert "X-Request-ID" in request.headers
        assert request.headers["Accept"] == "application/x-ndjson"
        return httpx.Response(200, json={"text": "Проверь баланс"})

    upstream_client = httpx.AsyncClient
    with patch("backend.app.httpx.AsyncClient", lambda **kwargs: upstream_client(
        transport=httpx.MockTransport(handle_stream), **kwargs,
    )):
        stream = client.post(
            "/api/voice/transcribe",
            headers={"X-CSRF-Token": csrf, "Accept": "application/x-ndjson",
                     "X-BBAgent-Audio-Scope": "synthetic-smoke"},
            files={"file": ("voice.webm", b"\x1a\x45\xdf\xa3audio", "audio/webm")},
        )
        assert stream.status_code == 200
        assert '"type": "final"' in stream.text


def test_rate_limit_enforced():
    client = TestClient(app)
    csrf = client.get("/session").json()["csrf"]
    web_app.limiter.reset()
    # OTP_RATE_LIMIT defaults to 10/minute; 11th call should hit 429
    for idx in range(10):
        res = client.post(
            "/payments/nonexistent-pay/challenge",
            headers={"X-CSRF-Token": csrf},
            json={"version": 1},
        )
        assert res.status_code == 404
    limited = client.post(
        "/payments/nonexistent-pay/challenge",
        headers={"X-CSRF-Token": csrf},
        json={"version": 1},
    )
    assert limited.status_code == 429
    assert limited.json()["code"] == "RATE_LIMITED"


def test_postgres_store_dsn_and_mock_pool():
    with pytest.raises(RuntimeError):
        normalize_pg_dsn("sqlite:///tmp/test.db")
    assert normalize_pg_dsn("postgres://u:p@db:5432/web") == "postgresql://u:p@db:5432/web"
    assert "BIGSERIAL" in PG_SCHEMA_SQL

    store = PostgresWebStore("postgresql://u:p@db:5432/web")
    executed = []

    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed.append((sql, params))
            return self

        def fetchone(self):
            return {"id": "s1", "actor": "a1"}

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return FakeCursor()

        def execute(self, sql, params=None):
            executed.append((sql, params))
            return FakeCursor()

        def commit(self):
            pass

    class FakePool:
        def open(self):
            pass

        def close(self):
            pass

        def connection(self):
            return FakeConn()

    store.pool = FakePool()
    store.open()
    row = store.get_session("s1")
    assert row == {"id": "s1", "actor": "a1"}
    assert any("CREATE TABLE IF NOT EXISTS sessions" in sql for sql, _ in executed)
    assert any("SELECT * FROM sessions WHERE id=%s" in sql for sql, _ in executed)

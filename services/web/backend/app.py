import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID, uuid4

import httpx
import psycopg
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException, MultiPartParser

from .db import MemoryWebStore, PostgresWebStore
from .demo import run_demo
from .documents import MAX_DOCUMENT_BYTES, DocumentError, recognize_document

_IBAN_RE = re.compile(r"\b([A-Z]{2}\d{2}[A-Z0-9]{4,24})([A-Z0-9]{4})\b")
_PHONE_RE = re.compile(r"(?:\+?375|80)[\s\-()]*(?:\d{2})[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}")
_UNP_RE = re.compile(r"\b\d{9}\b")


def mask_pii(text: str) -> str:
    """Mask IBANs, Belarusian phone numbers, and 9-digit UNP values for safe logging."""
    masked = _IBAN_RE.sub(lambda m: f"{m.group(1)[:4]}****{m.group(2)}", text)
    masked = _PHONE_RE.sub("+375****", masked)
    masked = _UNP_RE.sub("***UNP***", masked)
    return masked


class _PiiMaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = mask_pii(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(mask_pii(a) if isinstance(a, str) else a for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: (mask_pii(v) if isinstance(v, str) else v) for k, v in record.args.items()}
        return True


logger = logging.getLogger("bbagent.web")
logger.addFilter(_PiiMaskingFilter())

BROKERS = os.getenv("BBAGENT_KAFKA", "").strip()
BANK_URL = os.getenv("BBAGENT_BANK_URL", "").strip().rstrip("/")
PROFILE_URL = os.getenv("BBAGENT_PROFILE_URL", "").strip().rstrip("/")
VOICE_URL = os.getenv("BBAGENT_VOICE_URL", "http://voice:8000/transcribe").strip()
VOICE_URL = VOICE_URL.rstrip("/")
if not VOICE_URL.endswith("/transcribe"):
    VOICE_URL += "/transcribe"
VOICE_SPEECH_URL = VOICE_URL.removesuffix("/transcribe") + "/speech"
COOKIE = "bbagent_bank" if BROKERS else "bbagent"
OIDC_COOKIE = "__Host-bbagent_oidc"
OIDC_AUTH_URL = os.getenv("BBAGENT_OIDC_AUTH_URL", "").strip()
OIDC_REDIRECT_URI = os.getenv("BBAGENT_OIDC_REDIRECT_URI", "").strip()
if OIDC_AUTH_URL or OIDC_REDIRECT_URI:
    redirects = [urlsplit(value) for value in (OIDC_AUTH_URL, OIDC_REDIRECT_URI)]
    if not BROKERS or any(
        url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment
        for url in redirects
    ) or redirects[1].path != "/auth/callback":
        raise RuntimeError("Configure both HTTPS OIDC URLs and enable Kafka in redirect login mode")
    COOKIE = "__Host-bbagent_bank"
SESSION_TTL_SECONDS = int(os.getenv("BBAGENT_SESSION_TTL", "28800"))
SHOW_DEMO_CREDENTIALS = os.getenv("BBAGENT_SHOW_DEMO_CREDENTIALS", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
DEMO_PASSWORD = os.getenv("KC_BOOTSTRAP_USER_PASSWORD", "").strip()
DEMO_ACCOUNTS = frozenset({"accountant", "director", "viewer", "bank_admin"})
SHOW_MOCK_OTP = os.getenv("BBAGENT_SHOW_MOCK_OTP", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
MOCK_OTP_CODE = os.getenv("BANK_OTP_MOCK_CODE", "0000").strip()
BANK_TIMEOUT = float(os.getenv("BBAGENT_BANK_TIMEOUT", "3.0"))
PROFILE_TIMEOUT = float(os.getenv("BBAGENT_PROFILE_TIMEOUT", "3.0"))
AUTH_TIMEOUT = float(os.getenv("BBAGENT_AUTH_TIMEOUT", "5.0"))
VOICE_TIMEOUT = float(os.getenv("BBAGENT_VOICE_TIMEOUT", "90.0"))
MAX_VOICE_BYTES = 10 * 1024 * 1024
ALLOWED_VOICE_MIME_TYPES = frozenset({
    "audio/webm", "audio/ogg", "audio/wav", "audio/x-wav", "audio/mpeg",
    "audio/mp3", "audio/mp4", "audio/m4a", "audio/flac", "video/webm",
})

CHAT_RATE_LIMIT = os.getenv("BBAGENT_CHAT_RATE_LIMIT", "30/minute")
VOICE_RATE_LIMIT = os.getenv("BBAGENT_VOICE_RATE_LIMIT", "10/minute")
DOCUMENT_SLOTS = asyncio.Semaphore(2)
OTP_RATE_LIMIT = os.getenv("BBAGENT_OTP_RATE_LIMIT", "10/minute")
# The bank sends the OTP synchronously before returning, so this call must wait
# longer than BANK_SMS_TIMEOUT_SECONDS on the bank side (15s by default).
OTP_SMS_TIMEOUT = float(os.getenv("BBAGENT_OTP_SMS_TIMEOUT", "20.0"))
CONFIRM_RATE_LIMIT = os.getenv("BBAGENT_CONFIRM_RATE_LIMIT", "10/minute")
limiter = Limiter(
    key_func=get_remote_address,
    enabled=os.getenv("BBAGENT_RATE_LIMIT_ENABLED", "true").strip().lower() in ("1", "true", "yes"),
)


def create_store() -> PostgresWebStore | MemoryWebStore:
    raw_dsn = (os.getenv("BBAGENT_DB_URL") or "").strip()
    if raw_dsn.lower() == "memory://":
        if BROKERS:
            raise RuntimeError("Kafka mode requires PostgreSQL for Web storage")
        return MemoryWebStore()
    if not raw_dsn:
        if BROKERS:
            raise RuntimeError("Configure BBAGENT_DB_URL for Kafka mode")
        else:
            return MemoryWebStore()
    return PostgresWebStore(raw_dsn)


STORE = create_store()

STATE_TO_STATUS = {
    "RUNNING": "working",
    "PROCESSING": "submitting",
    "WAITING_CONFIRMATION": "waiting_confirmation",
    "WAITING_CLARIFICATION": "clarify",
    "WAITING_DOCUMENTS": "waiting_documents",
    "COMPLETED": "complete",
    "CANCELLED": "cancelled",
    "FAILED": "failed",
}
FINAL_BANK_STATUSES = frozenset({
    "CREDITED", "RETURNED", "REJECTED", "CANCELLED", "EXECUTED",
    "Исполнен", "Зачислен", "Возвращён", "Отклонён", "Отменён",
})
SIGN_TRACE_OPERATIONS = frozenset({"POST /sign", "POST /sign rejected"})
REJECTED_BANK_STATUSES = frozenset({"REJECTED", "Отклонён", "Отклонен"})
UNSIGNED_BANK_STATUS_IDS = frozenset({17000, 17010, 17015})
UNSIGNED_BANK_STATUS_NAMES = frozenset({
    "DRAFT", "Черновик", "Готов к подписанию", "AWAITING_CONFIRMATION", "Требуется вторая подпись",
})
SIGNER_ROLES = frozenset({"CLIENT_ACCOUNTANT", "CLIENT_ADMIN"})
DEFAULT_ANSWERS = {
    "working": "Обрабатываем запрос…",
    "submitting": "Ожидаем ответ банка…",
    "waiting_confirmation": "Черновик готов. Проверьте реквизиты и подтвердите отправку.",
    "waiting_documents": "Банк ожидает документы.",
    "clarify": "Уточните детали запроса.",
    "complete": "Запрос выполнен.",
    "cancelled": "Черновик отменён. Платёж не отправлен.",
    "failed": "Не удалось выполнить операцию.",
}


def now():
    return datetime.now(UTC).isoformat()


def _valid_uuid(value: str | None) -> str:
    if value:
        try:
            return str(UUID(value))
        except ValueError:
            pass
    return str(uuid4())


def _extract_bearer(header_value: str | None) -> str | None:
    if not header_value:
        return None
    scheme, sep, token = header_value.partition(" ")
    if sep and scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return None


def _jwt_claims(token: str) -> dict:
    """Decode JWT payload without verifying signature (only call after profile-service validates token)."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return {}


def _cookie_secure(request: Request) -> bool:
    if OIDC_AUTH_URL:
        return True
    explicit = os.getenv("BBAGENT_COOKIE_SECURE", "").strip().lower()
    if explicit:
        return explicit in ("1", "true", "yes")
    return request.url.scheme == "https"


def _extract_bank_error(response: httpx.Response, fallback: str) -> str:
    try:
        payload = response.json()
    except ValueError:
        return fallback
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"].strip():
            return error["message"].strip()
        if isinstance(payload.get("code"), str) and isinstance(payload.get("message"), str) and payload["message"].strip():
            return payload["message"].strip()
        if isinstance(payload.get("detail"), str) and payload["detail"].strip():
            return payload["detail"].strip()
    return fallback


def session(request: Request):
    row = STORE.get_session(request.cookies.get(COOKIE))
    if not row:
        raise HTTPException(401, "Откройте банковскую сессию.")
    expires_at = row.get("expires_at")
    if expires_at is not None and float(expires_at) < time.time():
        STORE.delete_session(row["id"])
        raise HTTPException(401, "Сессия истекла. Войдите снова.")
    return row


def verify(request: Request):
    row = session(request)
    if not secrets.compare_digest(row["csrf"], request.headers.get("x-csrf-token", "")):
        raise HTTPException(403, "Обновите страницу для подтверждения сессии.")
    return row


def envelope(kind, row, payload):
    return {"event_id": str(uuid4()), "type": kind, "schema_version": 1, "run_id": row["id"],
                "trace_id": row["trace"], "causation_id": payload.get("decision_id") or row["request_key"],
                "timestamp": now(), "payload": payload}


def emit(kind, row, payload):
    event = envelope(kind, row, payload)
    STORE.insert_outbox(event["event_id"], json.dumps(event))


def owned(owner, run_id):
    row = STORE.get_owned_run(owner, run_id)
    if row is None:
        raise HTTPException(404, "Запрос не найден в этой сессии.")
    return row


def snapshot(row):
    return json.loads(row["data"]) | {"run_id": row["id"], "version": row["version"], "trace_id": row["trace"]}


def replace(row, data):
    STORE.update_run(row["id"], data)


def find_payment(owner, payment_id):
    found = STORE.find_payment(owner, payment_id)
    if not found:
        raise HTTPException(404, "Платёж не найден в этой сессии.")
    return found


def normalize_run_updated(current: dict, data: dict, event_time: str | None = None) -> dict:
    """Normalize coordinator/MX RunUpdated payload (kafka.schema.json) into the web UI snapshot."""
    version = int(data["version"])
    state = data.get("state")
    if isinstance(state, str) and state in STATE_TO_STATUS:
        status = STATE_TO_STATUS[state]
    elif isinstance(data.get("status"), str) and data["status"].strip():
        status = data["status"].strip()
    else:
        status = current.get("status", "working")

    bank_result_raw = data.get("bank_result")
    payment_status_raw = data.get("payment_status")
    bank_info: dict = {}
    if isinstance(bank_result_raw, dict):
        bank_info.update(bank_result_raw)
    if isinstance(payment_status_raw, dict):
        bank_info.update(payment_status_raw)

    payment = current.get("payment")
    if isinstance(data.get("card"), dict):
        card = data["card"]
        doc_id_raw = card.get("document_id") or bank_info.get("document_id")
        payment = {
            "id": str(card["payment_id"]),
            "version": int(card["draft_version"]),
            "recipient": str(card["recipient"]),
            "account": str(card["account_id"]),
            "purpose": str(card["purpose"]),
            "amount": str(card["amount"]),
            "fee": str(card.get("fee", "0.00")),
            "total": str(card.get("total", card["amount"])),
            "currency": str(card.get("currency", "BYN")),
        }
        if doc_id_raw is not None:
            payment["document_id"] = str(doc_id_raw)
        if card.get("min_balance") is not None:
            payment["min_balance"] = str(card["min_balance"])
        for field in ("recipient_account", "recipient_account_check", "created_at", "policy_checks"):
            if field in card:
                payment[field] = card[field]
    elif isinstance(data.get("payment"), dict):
        payment = data["payment"]

    bank_status = (
        data.get("bank_status")
        or bank_info.get("display_status")
        or bank_info.get("status")
        or current.get("bank_status")
    )
    document_date = data.get("document_date") or bank_info.get("document_date") or current.get("document_date")
    signed_at = data.get("signed_at") or bank_info.get("signed_at") or current.get("signed_at")
    bank_accepted_at = data.get("bank_accepted_at") or bank_info.get("bank_accepted_at") or current.get("bank_accepted_at")
    confirmed_at = data.get("confirmed_at") or current.get("confirmed_at")

    balance = (
        data.get("balance")
        or bank_info.get("account_balance_after")
        or bank_info.get("available")
    )
    if balance is None and bank_info.get("operation") == "Balance":
        balance = bank_info.get("balance")
        if balance is None and isinstance(bank_info.get("accounts"), list) and bank_info["accounts"]:
            first_account = bank_info["accounts"][0]
            if isinstance(first_account, dict):
                balance = first_account.get("available") or first_account.get("balance")
    if balance is None:
        balance = current.get("balance")

    rejection_text = None
    reasons = bank_info.get("rejection_reasons")
    if isinstance(reasons, list):
        parts = [str(item["reason"]).strip() for item in reasons if isinstance(item, dict) and item.get("reason")]
        if parts:
            rejection_text = "; ".join(parts)

    answer = (
        data.get("answer")
        or data.get("message")
        or data.get("rejection")
        or rejection_text
        or bank_info.get("next_step")
        or bank_info.get("reason")
        or (bank_status if isinstance(bank_status, str) and bank_info else None)
        or (current.get("answer") if status == current.get("status") else None)
        or DEFAULT_ANSWERS.get(status, "Обрабатываем запрос…")
    )

    updated = {
        "message": current.get("message"),
        "status": status,
        "answer": answer,
        "upstream_version": version,
    }
    activity = data.get("activity") or current.get("activity")
    if status == "working" and activity in ("assistant", "bank", "rules", "draft"):
        updated["activity"] = activity
    stages = current.get("stages", [])
    stage = updated.get("activity") or status
    if not stages or stages[-1]["code"] != stage:
        stages = (stages + [{"code": stage, "at": event_time}])[-24:]
    updated["stages"] = stages
    if payment is not None:
        updated["payment"] = payment
        history = current.get("payment_history", []) if payment["id"] == (current.get("payment") or {}).get("id") else []
        bank_code = bank_info.get("status")
        bank_version = bank_info.get("state_version")
        if (
            bank_info.get("payment_id") == payment["id"]
            and type(bank_version) is int
            and isinstance(bank_code, str)
            and (not history or bank_version > history[-1]["version"])
        ):
            history = (history + [{
                "version": bank_version, "code": bank_code, "label": bank_status or bank_code, "at": event_time,
            }])[-24:]
        if history:
            updated["payment_history"] = history
    if bank_status is not None:
        updated["bank_status"] = str(bank_status)
    if document_date is not None:
        updated["document_date"] = document_date
    if signed_at is not None:
        updated["signed_at"] = signed_at
    if bank_accepted_at is not None:
        updated["bank_accepted_at"] = bank_accepted_at
    if confirmed_at is not None:
        updated["confirmed_at"] = confirmed_at
    if balance is not None:
        updated["balance"] = str(balance)
    next_step = data.get("next_step") or bank_info.get("next_step")
    if next_step is None and not bank_info and status == current.get("status"):
        next_step = current.get("next_step")
    if next_step is not None:
        updated["next_step"] = next_step

    merged_bank_result = bank_info or current.get("bank_result")
    if merged_bank_result:
        updated["bank_result"] = merged_bank_result

    for field in ("sources", "trace", "forecast", "plan", "audit"):
        value = data.get(field) if field in data else current.get(field)
        if value is not None:
            updated[field] = value

    if "trace" in data and payment is not None and payment["id"] == (current.get("payment") or {}).get("id"):
        trace = updated.get("trace") or []
        decision_ids = {step.get("decision_id") for step in trace if step.get("operation") in SIGN_TRACE_OPERATIONS}
        local_signatures = [
            step for step in current.get("trace", [])
            if step.get("operation") in SIGN_TRACE_OPERATIONS and step.get("decision_id") not in decision_ids
        ]
        if local_signatures:
            updated["trace"] = trace + local_signatures

    raw_choices = data.get("choices") if "choices" in data else data.get("clarify_options") if "clarify_options" in data else data.get("options")
    if raw_choices is not None:
        updated["choices"] = raw_choices
    elif status == "clarify" and current.get("choices"):
        updated["choices"] = current["choices"]

    return updated


async def bridge():
    from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

    bootstrap = [item.strip() for item in BROKERS.split(",") if item.strip()]
    group_id = os.getenv("BBAGENT_KAFKA_GROUP", "bbagent-web")
    while True:
        try:
            async with (
                AIOKafkaProducer(bootstrap_servers=bootstrap, acks="all") as producer,
                AIOKafkaConsumer(
                    "ui.events", bootstrap_servers=bootstrap, group_id=group_id,
                    auto_offset_reset="earliest", enable_auto_commit=False,
                ) as consumer,
            ):
                while True:
                    for item in STORE.list_outbox(20):
                        event = json.loads(item["body"])
                        await producer.send_and_wait("ui.commands", item["body"].encode(), key=event["run_id"].encode())
                        STORE.delete_outbox(item["id"])
                    batches = await consumer.getmany(timeout_ms=300, max_records=50)
                    for batch in batches.values():
                        for message in batch:
                            try:
                                event = json.loads(message.value)
                                if not isinstance(event, dict) or event.get("type") != "RunUpdated" or event.get("schema_version") != 1:
                                    continue
                                data = event["payload"]
                                if not isinstance(data, dict):
                                    continue
                                version = int(data["version"])
                                row = STORE.get_run_by_trace(event["run_id"], event["trace_id"])
                                if row is None:
                                    continue
                                current = json.loads(row["data"])
                                if version <= current.get("upstream_version", -1):
                                    continue
                                replace(row, normalize_run_updated(current, data, event.get("timestamp")))
                            except (KeyError, ValueError, TypeError, json.JSONDecodeError):
                                continue
                    if batches:
                        await consumer.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Kafka bridge disconnected")
            await asyncio.sleep(2)


@asynccontextmanager
async def lifespan(app):
    STORE.open()
    task = asyncio.create_task(bridge()) if BROKERS else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        STORE.close()


docs_enabled = (not BROKERS) or os.getenv("BBAGENT_ENABLE_DOCS", "").strip().lower() in ("1", "true", "yes")
app = FastAPI(
    title="BBAgent Web",
    lifespan=lifespan,
    docs_url="/docs" if docs_enabled else None,
    redoc_url="/redoc" if docs_enabled else None,
    openapi_url="/openapi.json" if docs_enabled else None,
)
app.state.limiter = limiter


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
    )
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path.startswith("/auth/") or request.url.path == "/session":
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": "Слишком много запросов. Повторите попытку чуть позже.", "code": "RATE_LIMITED"},
    )


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail if isinstance(exc.detail, str) else "Не удалось выполнить запрос."
    return JSONResponse(status_code=exc.status_code, content={"detail": detail, "code": f"HTTP_{exc.status_code}"})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": "Проверьте корректность введённых данных.", "code": "VALIDATION_ERROR"},
    )


@app.exception_handler(psycopg.Error)
async def db_error_handler(request: Request, exc: psycopg.Error):
    logger.error("Database operation failed method=%s error_type=%s", request.method, type(exc).__name__)
    return JSONResponse(
        status_code=503,
        content={"detail": "Временная ошибка хранилища. Повторите попытку.", "code": "STORAGE_ERROR"},
    )


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    logger.error("Request failed method=%s error_type=%s", request.method, type(exc).__name__)
    return JSONResponse(
        status_code=500,
        content={"detail": "Внутренняя ошибка сервиса. Попробуйте ещё раз.", "code": "INTERNAL_ERROR"},
    )


@app.get("/health")
async def health():
    return {"service": "web", "status": "ok"}


@app.get("/health/ready")
async def health_ready():
    STORE.ping()
    return {"service": "web", "status": "ready", "mode": "kafka" if BROKERS else "demo"}


async def _resolve_profile_bearer(token: str) -> tuple[str, str, str, bool]:
    try:
        async with httpx.AsyncClient(timeout=PROFILE_TIMEOUT) as client:
            res = await client.get(
                f"{PROFILE_URL}/api/v1/users/me",
                headers={"Authorization": f"Bearer {token}"},
            )
    except httpx.HTTPError:
        raise HTTPException(503, "Сервис профилей временно недоступен.")
    if res.status_code in (401, 403):
        raise HTTPException(401, "Сессия истекла. Войдите снова.")
    if res.status_code >= 500:
        raise HTTPException(503, "Сервис профилей временно недоступен.")
    try:
        profile = res.json()
    except ValueError:
        raise HTTPException(502, "Некорректный ответ сервиса профилей.")
    sub = str(profile.get("sub") or "").strip()
    if not sub:
        raise HTTPException(401, "Укажите активный профиль через приложение.")

    claims = _jwt_claims(token)
    roles = set(claims.get("realm_access", {}).get("roles", [])) if isinstance(claims.get("realm_access"), dict) else set()
    actor = str(claims.get("bank_user_id") or sub).strip()
    client_id = str(claims.get("bank_client_id") or "").strip()
    if not client_id.isascii() or not client_id.isdecimal():
        raise HTTPException(401, "Укажите активный профиль через приложение.")
    can_sign = bool(SIGNER_ROLES & roles) and actor.isascii() and actor.isdecimal()
    return sub, actor, client_id, can_sign


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=128)


@app.post("/auth/login")
@limiter.limit("10/minute")
async def login(body: LoginBody, request: Request, response: Response):
    if OIDC_AUTH_URL:
        raise HTTPException(405, "Войдите через страницу банка.")
    if not BROKERS:
        return await open_session(request, response)
    access_token = await _exchange_keycloak_token({
        "grant_type": "password",
        "username": body.username.strip(),
        "password": body.password,
        "scope": "openid profile email",
    })
    return await _establish_session(request, response, access_token)


async def _exchange_keycloak_token(form: dict[str, str]) -> str:
    token_url = os.getenv("BBAGENT_KEYCLOAK_TOKEN_URL", "").strip()
    client_id = os.getenv("BBAGENT_KEYCLOAK_CLIENT_ID", "").strip()
    client_secret = os.getenv("BBAGENT_KEYCLOAK_CLIENT_SECRET", "").strip()
    if not token_url or not client_id or not PROFILE_URL:
        raise HTTPException(503, "Аутентификация через Keycloak не настроена.")
    form["client_id"] = client_id
    if client_secret:
        form["client_secret"] = client_secret
    try:
        async with httpx.AsyncClient(timeout=AUTH_TIMEOUT, trust_env=False) as client:
            token_res = await client.post(token_url, data=form)
    except httpx.HTTPError:
        raise HTTPException(503, "Сервис аутентификации временно недоступен.")
    if token_res.status_code in (400, 401, 403):
        raise HTTPException(401, "Неверный логин или пароль.")
    if token_res.status_code >= 500:
        raise HTTPException(503, "Сервис аутентификации временно недоступен.")
    try:
        token_payload = token_res.json()
    except ValueError:
        raise HTTPException(502, "Некорректный ответ сервиса аутентификации.")
    access_token = token_payload.get("access_token") if isinstance(token_payload, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise HTTPException(401, "Токен доступа не получен.")
    return access_token


async def _establish_session(request: Request, response: Response, access_token: str):
    owner_id, actor, client_num, can_sign = await _resolve_profile_bearer(access_token)
    sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    expires_at = time.time() + SESSION_TTL_SECONDS
    STORE.create_session(sid, actor, client_num, int(can_sign), csrf, owner_id, access_token, expires_at)
    response.set_cookie(COOKIE, sid, httponly=True, samesite="strict", secure=_cookie_secure(request), max_age=SESSION_TTL_SECONDS)
    return {"csrf": csrf, "demo": False, "can_sign": can_sign, "balance": None}


@app.get("/auth/start")
@limiter.limit("10/minute")
async def start_oidc(request: Request):
    if not OIDC_AUTH_URL:
        raise HTTPException(404)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    params = urlencode({
        "client_id": os.environ["BBAGENT_KEYCLOAK_CLIENT_ID"],
        "response_type": "code",
        "redirect_uri": OIDC_REDIRECT_URI,
        "scope": "openid profile email",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    response = RedirectResponse(f"{OIDC_AUTH_URL}?{params}", status_code=303)
    response.set_cookie(OIDC_COOKIE, f"{state}.{verifier}", max_age=300, httponly=True, secure=True, samesite="lax")
    return response


@app.get("/auth/callback")
@limiter.limit("20/minute")
async def finish_oidc(request: Request, code: str = "", state: str = ""):
    if not OIDC_AUTH_URL:
        raise HTTPException(404)
    saved_state, _, verifier = request.cookies.get(OIDC_COOKIE, "").partition(".")
    if (
        not code or len(code) > 2048 or len(state) != 43 or not state.isascii()
        or len(saved_state) != 43 or not saved_state.isascii()
        or len(verifier) != 64 or not verifier.isascii() or not secrets.compare_digest(state, saved_state)
    ):
        raise HTTPException(400, "Срок входа истёк. Начните вход заново.")
    token = await _exchange_keycloak_token({
        "grant_type": "authorization_code",
        "redirect_uri": OIDC_REDIRECT_URI,
        "code": code,
        "code_verifier": verifier,
    })
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(OIDC_COOKIE, secure=True, httponly=True, samesite="lax")
    await _establish_session(request, response, token)
    return response


@app.get("/session")
async def open_session(request: Request, response: Response):
    try:
        row = session(request)
    except HTTPException:
        access_token = None
        if BROKERS:
            gateway_secret = os.getenv("BBAGENT_GATEWAY_SECRET", "")
            supplied_secret = request.headers.get("x-gateway-secret", "")
            bearer = _extract_bearer(request.headers.get("authorization"))
            if gateway_secret and secrets.compare_digest(gateway_secret, supplied_secret):
                actor = request.headers.get("x-actor-id")
                client = request.headers.get("x-client-id")
                if not actor or not client or not actor.isascii() or not actor.isdecimal() or not client.isascii() or not client.isdecimal():
                    raise HTTPException(401, "Укажите активный профиль через приложение.")
                owner_id = request.headers.get("x-owner-id", "").strip() or actor
                can_sign = request.headers.get("x-can-sign") == "true"
                access_token = bearer or request.headers.get("x-access-token") or None
            elif bearer and PROFILE_URL:
                owner_id, actor, client, can_sign = await _resolve_profile_bearer(bearer)
                access_token = bearer
            else:
                if OIDC_AUTH_URL:
                    return JSONResponse(status_code=401, content={"code": "OIDC_LOGIN_REQUIRED"})
                raise HTTPException(401, "Откройте банковскую сессию через приложение.")
        else:
            actor, client, can_sign = str(uuid4()), "demo-client", True
            owner_id = actor
        sid, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        expires_at = time.time() + SESSION_TTL_SECONDS
        row = STORE.create_session(sid, actor, client, int(can_sign), csrf, owner_id, access_token, expires_at)
        response.set_cookie(COOKIE, sid, httponly=True, samesite="strict", secure=_cookie_secure(request), max_age=SESSION_TTL_SECONDS)
    return {"csrf": row["csrf"], "demo": not BROKERS, "can_sign": bool(row["can_sign"]),
                "balance": row["balance"] if not BROKERS else None}


@app.get("/profile")
async def profile(request: Request, response: Response):
    row = session(request)
    name = username = phone = None
    token = row.get("access_token")
    if token and PROFILE_URL:
        try:
            async with httpx.AsyncClient(timeout=PROFILE_TIMEOUT) as client:
                res = await client.get(
                    f"{PROFILE_URL}/api/v1/users/me",
                    headers={"Authorization": f"Bearer {token}"},
                )
            if res.status_code == 200:
                data = res.json()
                if isinstance(data, dict):
                    username = str(data.get("preferred_username") or "").strip() or None
                    name = str(data.get("name") or "").strip() or None
                    if not name:
                        parts = [data.get("given_name"), data.get("family_name")]
                        name = " ".join(str(part).strip() for part in parts if part) or None
                    phone = str(data.get("phone") or "").strip() or None
        except (httpx.HTTPError, ValueError):
            pass
    if not BROKERS and not username:
        username = "demo"
        name = name or "Демо-клиент"
    response.headers["Cache-Control"] = "no-store"
    return {
        "name": name or username or "Профиль",
        "username": username,
        "phone": phone,
        # Password is shown only for the demo seed accounts and only when explicitly enabled.
        "password": DEMO_PASSWORD
        if SHOW_DEMO_CREDENTIALS and DEMO_PASSWORD and username in DEMO_ACCOUNTS
        else None,
        "can_sign": bool(row["can_sign"]),
    }


class Chat(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    continuation_id: str | None = None
    choice_id: str | None = None


@app.post("/chat", status_code=202)
@limiter.limit(CHAT_RATE_LIMIT)
async def chat(body: Chat, request: Request, idempotency_key: str = Header(min_length=8, max_length=128)):
    row = verify(request)
    existing = STORE.get_run_by_key(row["id"], idempotency_key)
    if existing:
        return {"run_id": existing["id"]}
    if not body.message.strip():
        raise HTTPException(422, "Введите запрос.")
    previous = json.loads(owned(row["id"], body.continuation_id)["data"]) if body.continuation_id else None
    run_id, trace = str(uuid4()), str(uuid4())
    data = {
        "status": "working", "answer": "Обрабатываем запрос…",
        "stages": [{"code": "working", "at": now()}],
    }
    version = 0
    if not BROKERS:
        declined = body.message.strip().lower().rstrip(".!") in {"нет", "отмени", "отмена", "отменить платёж"}
        if declined and previous and previous.get("status") == "waiting_confirmation":
            payment = previous["payment"]
            await cancel(payment["id"], Version(version=payment["version"]), request)
            data = {"status": "cancelled", "answer": "Черновик отменён. Платёж не отправлен.",
                        "trace": [{"operation": "Отмена черновика", "outcome": "Запрошена пользователем"}]}
        else:
            data = run_demo(body.message, Decimal(row["balance"]), previous)
        version = 1
    data["message"] = body.message
    owner_id = row["owner_id"] or row["actor"]
    inserted = STORE.insert_run(run_id, row["id"], idempotency_key, version, trace, data)
    if BROKERS:
        emit("ChatSubmitted", inserted, dict(
            command_id=idempotency_key,
            owner_id=f"client:{row['client']}:{owner_id}",
            message=body.message,
            **({"continuation_id": body.continuation_id} if previous is not None else {}),
            **({"choice_id": body.choice_id} if body.choice_id else {}),
        ))
    return {"run_id": run_id}


@app.post("/api/voice/transcribe")
@limiter.limit(VOICE_RATE_LIMIT)
async def voice_transcribe(request: Request):
    verify(request)

    class UploadTooLarge(MultiPartException):
        pass

    async def bounded_body():
        length = 0
        async for chunk in request.stream():
            length += len(chunk)
            if length > MAX_VOICE_BYTES + 16 * 1024:
                raise UploadTooLarge("Audio upload exceeds limit")
            yield chunk

    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data;"):
        raise HTTPException(422, "Для распознавания нужен аудиофайл.")
    try:
        form = await MultiPartParser(request.headers, bounded_body(), max_files=1, max_fields=0).parse()
    except UploadTooLarge:
        raise HTTPException(413, "Аудиофайл слишком большой (максимум 10 МБ).") from None
    except MultiPartException:
        raise HTTPException(422, "Некорректная загрузка аудиофайла.") from None
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "Для распознавания нужен аудиофайл.")
        content_type = (file.content_type or "").split(";")[0].strip().lower()
        if content_type not in ALLOWED_VOICE_MIME_TYPES:
            raise HTTPException(422, "Неподдерживаемый формат аудио.")
        content = await file.read(MAX_VOICE_BYTES + 1)
    finally:
        await form.close()
    if not content:
        raise HTTPException(422, "Пустой аудиофайл.")
    if len(content) > MAX_VOICE_BYTES:
        raise HTTPException(413, "Аудиофайл слишком большой (максимум 10 МБ).")
    req_id = _valid_uuid(request.headers.get("x-request-id"))
    if "application/x-ndjson" in request.headers.get("accept", ""):
        return StreamingResponse(
            _voice_events(content, content_type, req_id),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )
    try:
        async with httpx.AsyncClient(timeout=VOICE_TIMEOUT, trust_env=False) as client:
            res = await client.post(
                VOICE_URL,
                files={"file": ("voice", content, content_type)},
                headers={"X-Request-ID": req_id},
            )
    except httpx.TimeoutException:
        logger.warning("Voice upstream timed out bytes=%d mime=%s", len(content), content_type)
        raise HTTPException(504, "Распознавание заняло больше времени. Запись сохранена для повтора.") from None
    except httpx.HTTPError:
        logger.warning("Voice upstream unavailable bytes=%d mime=%s", len(content), content_type)
        raise HTTPException(503, "Сервис распознавания речи временно недоступен. Повторите отправку записи.") from None
    logger.info("Voice transcribe bytes=%d mime=%s status=%d", len(content), content_type, res.status_code)
    if res.status_code >= 500:
        raise HTTPException(503, "Распознавание пока недоступно. Повторите отправку записи через несколько секунд.")
    if res.status_code >= 400:
        raise HTTPException(422, "Не удалось распознать речь. Попробуйте записать ещё раз.")
    try:
        payload = res.json()
    except ValueError:
        raise HTTPException(502, "Некорректный ответ сервиса распознавания речи.")
    if (
        not isinstance(payload, dict) or not isinstance(payload.get("text"), str)
        or len(payload["text"]) > 4000 or not isinstance(payload.get("language"), str)
        or type(payload.get("duration_ms")) is not int or not 0 <= payload["duration_ms"] <= 60_000
    ):
        raise HTTPException(502, "Некорректный ответ сервиса распознавания речи.")
    return {
        "text": payload["text"],
        "language": payload["language"],
        "duration_ms": payload["duration_ms"],
    }


async def _voice_events(content: bytes, content_type: str, req_id: str):
    unavailable = "Распознавание пока недоступно. Запись сохранена для повтора."
    yield '{"type":"status","stage":"uploaded"}\n'
    try:
        async with (
            httpx.AsyncClient(timeout=VOICE_TIMEOUT, trust_env=False) as client,
            client.stream(
                "POST", VOICE_URL, files={"file": ("voice", content, content_type)},
                headers={
                    "X-Request-ID": req_id,
                    "Accept": "application/x-ndjson",
                },
            ) as response,
        ):
            response.raise_for_status()
            if response.headers.get("content-type", "").startswith("application/json"):
                event = json.loads(await response.aread())
                if isinstance(event, dict) and isinstance(event.get("text"), str) and len(event["text"]) <= 4000:
                    yield json.dumps({"type": "final", "text": event["text"]}) + "\n"
                    return
                raise ValueError("Invalid voice response")
            async for line in response.aiter_lines():
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("Invalid voice event")  # noqa: TRY004
                kind = event.get("type")
                if kind == "status" and event.get("stage") in ("decoding", "recognizing"):
                    yield json.dumps({"type": kind, "stage": event["stage"]}) + "\n"
                    continue
                if kind == "error":
                    if event.get("code") == 422:
                        unavailable = "Не удалось распознать речь. Попробуйте записать ещё раз."
                    break
                text = event.get("text")
                if kind not in ("partial", "final") or not isinstance(text, str) or len(text) > 4000:
                    raise ValueError("Invalid voice event")
                yield json.dumps({"type": kind, "text": text}, ensure_ascii=False) + "\n"
                if kind == "final":
                    return
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Voice stream failed type=%s", type(exc).__name__)
    yield json.dumps({"type": "error", "detail": unavailable}, ensure_ascii=False) + "\n"


@app.post("/api/documents/recognize")
@limiter.limit("10/minute")
async def document_recognize(request: Request):
    verify(request)
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data;"):
        raise HTTPException(422, "Выберите файл для распознавания.")
    if DOCUMENT_SLOTS.locked():
        raise HTTPException(429, "Распознавание занято. Повторите попытку через несколько секунд.")

    class UploadTooLarge(MultiPartException):
        pass

    async def bounded_body():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_DOCUMENT_BYTES + 16 * 1024:
                raise UploadTooLarge("Document exceeds upload limit")
            yield chunk

    async with DOCUMENT_SLOTS:
        try:
            form = await MultiPartParser(request.headers, bounded_body(), max_files=1, max_fields=0).parse()
        except UploadTooLarge:
            raise HTTPException(413, "Файл слишком большой. Максимум 8 МБ.") from None
        except MultiPartException:
            raise HTTPException(422, "Не удалось загрузить файл.") from None
        try:
            file = form.get("file")
            if not isinstance(file, UploadFile) or not file.filename:
                raise HTTPException(422, "Выберите файл для распознавания.")
            filename = file.filename
            content = await file.read(MAX_DOCUMENT_BYTES + 1)
        finally:
            await form.close()
        if len(content) > MAX_DOCUMENT_BYTES:
            raise HTTPException(413, "Файл слишком большой. Максимум 8 МБ.")
        if not content:
            raise HTTPException(422, "Файл пуст.")
        try:
            return await run_in_threadpool(recognize_document, filename, content)
        except DocumentError as exc:
            raise HTTPException(422, str(exc)) from None


@app.get("/runs")
async def history(request: Request):
    row = session(request)
    return [snapshot(item) for item in STORE.list_runs(row["id"], 50)]


@app.get("/runs/{run_id}")
async def get_run(run_id: str, request: Request):
    return snapshot(owned(session(request)["id"], run_id))


@app.get("/runs/{run_id}/events")
async def events(run_id: str, request: Request, after: int = -1):
    owner = session(request)["id"]
    owned(owner, run_id)
    try:
        after = max(after, int(request.headers.get("last-event-id", "-1")))
    except ValueError:
        pass

    async def stream():
        version = after
        idle_ticks = 0
        yield "retry: 1500\n\n"
        while not await request.is_disconnected():
            try:
                row = owned(owner, run_id)
            except HTTPException:
                break
            if row["version"] > version:
                version = row["version"]
                idle_ticks = 0
                yield f"id: {version}\nevent: RunUpdated\ndata: {json.dumps(snapshot(row))}\n\n"
            else:
                idle_ticks += 1
                if idle_ticks >= 4:
                    idle_ticks = 0
                    yield ": heartbeat\n\n"
            await asyncio.sleep(0.25)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/runs/{run_id}/speech")
@limiter.limit("12/minute")
async def run_speech(run_id: str, request: Request):
    row = owned(session(request)["id"], run_id)
    data = json.loads(row["data"])
    text = data.get("answer")
    if data["status"] in {"working", "submitting"} or not isinstance(text, str) or not text.strip():
        raise HTTPException(409, "Ответ ещё не готов к озвучиванию.")
    try:
        async with httpx.AsyncClient(timeout=VOICE_TIMEOUT, trust_env=False) as client:
            response = await client.post(VOICE_SPEECH_URL, json={"text": text[:4000]})
            response.raise_for_status()
            if response.headers.get("content-type") != "audio/mpeg" or not response.content:
                raise ValueError("Invalid voice service audio")
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Speech synthesis failed type=%s", type(exc).__name__)
        raise HTTPException(503, "Озвучивание ответа временно недоступно.") from None
    return Response(response.content, media_type="audio/mpeg", headers={"Cache-Control": "private, no-store"})


class Version(BaseModel):
    version: int = Field(ge=1)


class Confirmation(Version):
    token: str = Field(min_length=1, max_length=128)
    code: str = Field(pattern=r"^\d{4}$")


def sign_permission(row):
    if not row["can_sign"]:
        raise HTTPException(403, "У текущего пользователя нет права подписи.")


def eligible(data, payment, version):
    if payment["version"] != version or data["status"] != "waiting_confirmation":
        raise HTTPException(409, "Карточка устарела. Обновите состояние платежа.")


def bank_headers(actor=None):
    token = (actor["access_token"] if actor and "access_token" in actor and actor["access_token"] else None) or os.getenv("BBAGENT_BANK_TOKEN", "")
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _parse_int_id(value: str | None, error_message: str) -> int:
    if not value or not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise HTTPException(403, error_message)
    return int(value)


def _resolve_otp_target(client_id: str, document_id: str) -> tuple[str, bool]:
    explicit = (os.getenv("BBAGENT_BANK_OTP_URL") or os.getenv("BBAGENT_OTP_URL") or "").strip()
    if explicit:
        url = explicit.format(client_id=quote(client_id, safe=""), document_id=quote(document_id, safe=""))
        is_bank_otp = "/api/v1/clients/" in url and url.rstrip("/").endswith("/otp")
        return url, is_bank_otp
    if BANK_URL:
        return f"{BANK_URL}/api/v1/clients/{quote(client_id, safe='')}/documents/{quote(document_id, safe='')}/otp", True
    raise HTTPException(503, "Доставка SMS пока недоступна.")


def _doc_attr(doc: dict, enum_name: str) -> str | None:
    attrs = doc.get("attributes")
    if not isinstance(attrs, list):
        return None
    for item in attrs:
        if isinstance(item, dict) and item.get("enumName") == enum_name and item.get("value") is not None:
            text = str(item["value"]).strip()
            if text:
                return text
    return None


def _is_unsigned_bank_doc(doc: dict) -> bool:
    status = doc.get("status")
    if isinstance(status, dict):
        if status.get("id") in UNSIGNED_BANK_STATUS_IDS:
            return True
        name = status.get("name")
        return isinstance(name, str) and name.strip() in UNSIGNED_BANK_STATUS_NAMES
    if isinstance(status, str):
        return status.strip() in UNSIGNED_BANK_STATUS_NAMES
    return False


def _extract_sign_outcome(result: dict, decision: str) -> dict:
    status = result["status"]
    bank_status = status["name"] if isinstance(status, dict) else status
    if not isinstance(bank_status, str) or not bank_status.strip():
        raise ValueError("Invalid bank status")
    outcome: dict = {
        "bank_status": bank_status.strip(),
        "confirmed_at": now(),
        "decision_id": decision,
    }
    signed_at = result.get("signed_at") or result.get("signedAt")
    if signed_at:
        outcome["signed_at"] = signed_at
    bank_accepted_at = (
        result.get("bank_accepted_at")
        or result.get("accepted_at")
        or _doc_attr(result, "COMMON_COLUMNS_DATE_RECEIVED")
    )
    if bank_accepted_at:
        outcome["bank_accepted_at"] = bank_accepted_at
    document_date = result.get("document_date") or _doc_attr(result, "DOCUMENT_DATE")
    if document_date:
        outcome["document_date"] = document_date
    if result.get("account_balance_after") is not None:
        outcome["balance"] = str(result["account_balance_after"])
    return outcome


async def _fetch_bank_document(actor, payment: dict, payment_id: str, request_id: str) -> dict | None:
    if not BANK_URL:
        return None
    client_id = quote(actor["client"], safe="")
    bank_doc_id = str(payment.get("document_id") or payment_id)
    document_id = quote(bank_doc_id, safe="")
    try:
        async with httpx.AsyncClient(timeout=BANK_TIMEOUT) as client:
            response = await client.get(
                f"{BANK_URL}/api/v1/clients/{client_id}/documents/{document_id}",
                headers=bank_headers(actor) | {"X-Request-ID": request_id},
            )
            if response.status_code == 200:
                payload = response.json()
                return payload if isinstance(payload, dict) else None
    except (httpx.HTTPError, ValueError):
        return None
    return None


def _commit_sign_outcome(actor, row, payment_id: str, version: int, decision: str, outcome: dict, balance: Decimal | None = None):
    if balance is not None:
        STORE.update_session_balance(actor["id"], outcome["balance"])
    STORE.upsert_decision(payment_id, version, outcome)
    latest = owned(actor["id"], row["id"])
    current = json.loads(latest["data"])
    trace = current.get("trace", []) + [
        {
            "operation": "POST /sign",
            "outcome": outcome["bank_status"],
            "at": outcome.get("signed_at") or outcome.get("confirmed_at"),
            "decision_id": decision,
            "actor_id": str(actor["actor"]),
            "draft_version": version,
        }
    ]
    if BROKERS:
        if outcome["bank_status"] in REJECTED_BANK_STATUSES:
            next_status = "failed"
        elif outcome["bank_status"] in {"CANCELLED", "Отменён"}:
            next_status = "cancelled"
        elif outcome["bank_status"] in FINAL_BANK_STATUSES:
            next_status = "complete"
        else:
            next_status = "submitting"
    else:
        next_status = "complete"
    projected_status = (current.get("bank_result") or {}).get("status")
    if BROKERS and current.get("payment_history") and projected_status != "AWAITING_CONFIRMATION":
        replace(latest, current | {"confirmed_at": outcome["confirmed_at"], "trace": trace})
    else:
        replace(latest, current | outcome | {"status": next_status, "answer": outcome["bank_status"], "trace": trace})
    if BROKERS:
        emit("PaymentApproved", row, {
            "command_id": decision,
            "payment_id": payment_id,
            "draft_version": version,
            "decision_id": decision,
        })


@app.post("/payments/{payment_id}/challenge")
@limiter.limit(OTP_RATE_LIMIT)
async def challenge(
    payment_id: str,
    body: Version,
    request: Request,
    result: Response,
    idempotency_key: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None),
):
    actor = verify(request)
    sign_permission(actor)
    row, data, payment = find_payment(actor["id"], payment_id)
    req_id = _valid_uuid(x_request_id or row["trace"])
    if BROKERS and BANK_URL and data.get("status") == "submitting":
        saved = STORE.get_decision(payment_id, body.version)
        if saved and json.loads(saved["outcome"]).get("bank_status") == "Уточняем статус":
            doc = await _fetch_bank_document(actor, payment, payment_id, req_id)
            if doc is not None and _is_unsigned_bank_doc(doc):
                STORE.delete_decision(payment_id, body.version)
                data = data | {"status": "waiting_confirmation", "answer": DEFAULT_ANSWERS["waiting_confirmation"]}
                replace(row, data)
    eligible(data, payment, body.version)
    token = secrets.token_urlsafe(32)
    expires_in = 300
    phone_masked = None
    if BROKERS:
        signer_id = _parse_int_id(actor["actor"], "В профиле отсутствует идентификатор подписанта.")
        _parse_int_id(actor["client"], "В профиле отсутствует идентификатор клиента.")
        bank_doc_id = str(payment.get("document_id") or payment_id)
        delivery_url, is_bank_otp = _resolve_otp_target(actor["client"], bank_doc_id)
        payload = {"signerId": signer_id} if is_bank_otp else {
            "documentId": bank_doc_id,
            "signerId": actor["actor"],
            "version": body.version,
            "clientId": actor["client"],
        }
        try:
            async with httpx.AsyncClient(timeout=OTP_SMS_TIMEOUT) as client:
                response = await client.post(
                    delivery_url,
                    json=payload,
                    headers=bank_headers(actor) | {
                        "X-Request-ID": req_id,
                        "X-Idempotency-Key": idempotency_key or str(uuid4()),
                    },
                )
                if response.status_code in (401, 403):
                    raise HTTPException(403, _extract_bank_error(response, "Банк не подтвердил право подписи."))
                if response.status_code == 409:
                    raise HTTPException(409, _extract_bank_error(response, "Документ не готов к подтверждению."))
                if response.status_code in (400, 404, 422):
                    raise HTTPException(422, _extract_bank_error(response, "Не удалось запросить SMS для этого документа."))
                response.raise_for_status()
                try:
                    delivery = response.json()
                except ValueError:
                    delivery = {}
                if isinstance(delivery, dict) and isinstance(delivery.get("phoneMasked"), str):
                    phone_masked = delivery["phoneMasked"]
                if isinstance(delivery, dict) and isinstance(delivery.get("expiresAt"), str):
                    try:
                        deadline = datetime.fromisoformat(delivery["expiresAt"])
                        if deadline.tzinfo is None:
                            deadline = deadline.replace(tzinfo=UTC)
                        expires_in = max(1, min(expires_in, int(deadline.timestamp() - time.time())))
                    except (TypeError, ValueError):
                        pass
        except httpx.HTTPError:
            raise HTTPException(502, "Не удалось запросить SMS. Повторите попытку.")
    STORE.upsert_challenge(payment_id, actor["id"], body.version, token, time.time() + expires_in)
    result.headers["Cache-Control"] = "no-store"
    demo_code = "4201" if not BROKERS else os.getenv("BBAGENT_SYNTHETIC_OTP_CODE", "").strip()
    mock_code = MOCK_OTP_CODE if SHOW_MOCK_OTP and BROKERS else ""
    return {
        "token": token,
        "expires_in": expires_in,
        "phone_masked": phone_masked,
        "demo_code": demo_code if re.fullmatch(r"[0-9]{4}", demo_code) else None,
        "mock_code": mock_code if re.fullmatch(r"[0-9]{4}", mock_code) else None,
    }


@app.post("/payments/{payment_id}/confirm")
@limiter.limit(CONFIRM_RATE_LIMIT)
async def confirm(
    payment_id: str,
    body: Confirmation,
    request: Request,
    idempotency_key: str | None = Header(default=None),
    x_request_id: str | None = Header(default=None),
):
    actor = verify(request)
    sign_permission(actor)
    row, data, payment = find_payment(actor["id"], payment_id)
    req_id = _valid_uuid(x_request_id or row["trace"])
    saved = STORE.get_decision(payment_id, body.version)
    if saved:
        saved_outcome = json.loads(saved["outcome"])
        if saved_outcome.get("bank_status") != "Уточняем статус":
            return saved_outcome
        if BROKERS and BANK_URL:
            doc = await _fetch_bank_document(actor, payment, payment_id, req_id)
            if doc is not None:
                if _is_unsigned_bank_doc(doc):
                    STORE.delete_decision(payment_id, body.version)
                    data = data | {"status": "waiting_confirmation", "answer": DEFAULT_ANSWERS["waiting_confirmation"]}
                    replace(row, data)
                else:
                    outcome = _extract_sign_outcome(doc, saved_outcome.get("decision_id") or str(uuid4()))
                    STORE.delete_challenges(payment_id)
                    _commit_sign_outcome(actor, row, payment_id, body.version, outcome["decision_id"], outcome)
                    return outcome
            else:
                return saved_outcome
        else:
            return saved_outcome
    eligible(data, payment, body.version)
    auth = STORE.get_challenge(payment_id, actor["id"])
    if not auth or auth["version"] != body.version or auth["expires"] < time.time() or not secrets.compare_digest(auth["token"], body.token):
        raise HTTPException(409, "Подтверждение истекло. Запросите новый SMS-код.")

    if BROKERS:
        if not BANK_URL:
            raise HTTPException(503, "Банковский сервис не настроен.")
        signer_id = _parse_int_id(actor["actor"], "В профиле отсутствует идентификатор подписанта.")
        _parse_int_id(actor["client"], "В профиле отсутствует идентификатор клиента.")

    decision = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else str(uuid4())
    pending = {"bank_status": "Уточняем статус", "decision_id": decision}
    if not BROKERS and body.code != "4201":
        STORE.delete_challenges(payment_id)
        raise HTTPException(422, "Код неверный. Запросите новый SMS-код.")
    STORE.upsert_decision(payment_id, body.version, pending)
    if BROKERS:
        replace(row, data | {"status": "submitting", "answer": "Ожидаем ответ банка…"})
    balance = None
    if BROKERS:
        client_id = quote(actor["client"], safe="")
        bank_doc_id = str(payment.get("document_id") or payment_id)
        document_id = quote(bank_doc_id, safe="")
        try:
            async with httpx.AsyncClient(timeout=BANK_TIMEOUT) as client:
                response = await client.post(
                    f"{BANK_URL}/api/v1/clients/{client_id}/documents/{document_id}/sign",
                    json={"signerId": signer_id, "signType": "OTP_SMS", "signature": body.code},
                    headers=bank_headers(actor) | {"X-Request-ID": req_id, "X-Idempotency-Key": decision},
                )
                if response.status_code in (400, 401, 403, 404, 409, 422):
                    STORE.delete_challenges(payment_id)
                    STORE.delete_decision(payment_id, body.version)
                    msg = _extract_bank_error(response, "Банк отклонил подпись. Проверьте полномочия и запросите новый код.")
                    trace = data.get("trace", []) + [{
                        "operation": "POST /sign rejected",
                        "outcome": msg,
                        "at": now(),
                        "decision_id": decision,
                        "draft_version": body.version,
                    }]
                    replace(row, data | {"trace": trace})
                    status_code = 403 if response.status_code in (401, 403) else 409 if response.status_code == 409 else 422
                    raise HTTPException(status_code, msg)
                response.raise_for_status()
                outcome = _extract_sign_outcome(response.json(), decision)
                STORE.delete_challenges(payment_id)
        except HTTPException:
            raise
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            doc = await _fetch_bank_document(actor, payment, payment_id, req_id)
            if doc is not None:
                if _is_unsigned_bank_doc(doc):
                    STORE.delete_decision(payment_id, body.version)
                    replace(row, data)
                    timed_out = isinstance(exc, httpx.TimeoutException)
                    raise HTTPException(
                        504 if timed_out else 502,
                        "Банк не ответил вовремя. Документ не подписан. Повторите подтверждение."
                        if timed_out else "Банк вернул ошибку. Документ не подписан. Повторите подтверждение.",
                    )
                outcome = _extract_sign_outcome(doc, decision)
                STORE.delete_challenges(payment_id)
                _commit_sign_outcome(actor, row, payment_id, body.version, decision, outcome)
                return outcome
            emit("PaymentStatusRequested", row, {"command_id": decision, "payment_id": payment_id, "draft_version": body.version})
            return pending
    else:
        balance = Decimal(actor["balance"]) - Decimal(payment["total"])
        if balance < Decimal(payment.get("reserve", "0")):
            STORE.delete_challenges(payment_id)
            STORE.delete_decision(payment_id, body.version)
            replace(row, data | {"status": "failed", "answer": "С момента подготовки остаток изменился. Подготовьте новый черновик."})
            raise HTTPException(409, "Недостаточно средств для этого платежа.")
        STORE.delete_challenges(payment_id)
        outcome = {"bank_status": "Принят банком", "signed_at": now(), "confirmed_at": now(), "decision_id": decision, "balance": f"{balance:.2f}"}
    _commit_sign_outcome(actor, row, payment_id, body.version, decision, outcome, balance=balance)
    return outcome


class Change(Version):
    purpose: str | None = Field(default=None, min_length=1, max_length=200)
    recipient: str | None = Field(default=None, min_length=1, max_length=200)
    amount: str | None = Field(default=None, min_length=1, max_length=32)


@app.post("/payments/{payment_id}/cancel")
async def cancel(
    payment_id: str,
    body: Version,
    request: Request,
    idempotency_key: str | None = Header(default=None),
):
    actor = verify(request)
    row, data, payment = find_payment(actor["id"], payment_id)
    eligible(data, payment, body.version)
    STORE.delete_challenges(payment_id)
    if BROKERS:
        emit("CancelDraft", row, {"command_id": idempotency_key or str(uuid4()), "payment_id": payment_id, "draft_version": body.version})
    replace(row, data | {"status": "submitting" if BROKERS else "cancelled",
                             "answer": "Запрошена отмена черновика." if BROKERS else "Черновик отменён. Платёж не отправлен.",
                             "trace": data.get("trace", []) + [{"operation": "Отмена черновика", "outcome": "Запрошена пользователем"}]})
    return {"ok": True}


async def _edit_payment(payment_id: str, body: Change, request: Request, idempotency_key: str | None = None):
    actor = verify(request)
    row, data, payment = find_payment(actor["id"], payment_id)
    eligible(data, payment, body.version)
    if body.purpose is None and body.recipient is None and body.amount is None:
        raise HTTPException(422, "Укажите реквизиты для изменения.")
    changes: dict[str, Any] = {}
    local_updates: dict[str, Any] = {}
    if body.purpose is not None:
        cleaned_purpose = body.purpose.strip()
        if not cleaned_purpose:
            raise HTTPException(422, "Укажите назначение платежа.")
        if cleaned_purpose != payment.get("purpose"):
            changes["purpose"] = cleaned_purpose
            local_updates["purpose"] = cleaned_purpose
    if body.recipient is not None:
        cleaned_recipient = body.recipient.strip()
        if not cleaned_recipient:
            raise HTTPException(422, "Укажите получателя.")
        if cleaned_recipient != payment.get("recipient"):
            changes["counterparty_id"] = cleaned_recipient
            local_updates["recipient"] = cleaned_recipient
    if body.amount is not None:
        raw_amount = body.amount.strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
        try:
            parsed_amount = Decimal(raw_amount)
        except InvalidOperation as exc:
            raise HTTPException(422, "Укажите корректную сумму платежа.") from exc
        if not parsed_amount.is_finite() or parsed_amount <= 0:
            raise HTTPException(422, "Сумма платежа должна быть больше нуля.")
        formatted_amount = f"{parsed_amount:.2f}"
        if formatted_amount != payment.get("amount"):
            changes["amount"] = formatted_amount
            fee = Decimal(str(payment.get("fee", "0.00")))
            local_updates["amount"] = formatted_amount
            local_updates["total"] = f"{parsed_amount + fee:.2f}"
    if not changes:
        return {"ok": True}
    STORE.delete_challenges(payment_id)
    if BROKERS:
        emit("EditDraft", row, {
            "command_id": idempotency_key or str(uuid4()),
            "payment_id": payment_id,
            "draft_version": body.version,
            "changes": changes,
        })
        replace(row, data | {"status": "submitting", "answer": "Обновляем реквизиты…"})
    else:
        replace(row, data | {"payment": payment | local_updates | {"version": body.version + 1}})
    return {"ok": True}


@app.patch("/payments/{payment_id}")
async def edit(payment_id: str, body: Change, request: Request, idempotency_key: str | None = Header(default=None)):
    return await _edit_payment(payment_id, body, request, idempotency_key)


@app.post("/payments/{payment_id}/edit")
async def edit_post(payment_id: str, body: Change, request: Request, idempotency_key: str | None = Header(default=None)):
    return await _edit_payment(payment_id, body, request, idempotency_key)


distribution = Path(__file__).resolve().parents[1] / "dist"
if distribution.is_dir():
    app.mount("/", StaticFiles(directory=distribution, html=True), name="frontend")

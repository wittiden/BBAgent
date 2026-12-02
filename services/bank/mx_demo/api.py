import asyncio
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from uuid import UUID

import psycopg
from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .domain import (
    ACCOUNTANT_ID,
    DEMO_CLIENT_ID,
    DIRECTOR_ID,
    Actor,
    PaymentError,
    utc_text,
    validate_purpose,
)
from .kafka import publish_events
from .mx import MxCodec
from .payments import Payments, require_signer
from .storage import Storage, encode
from .workflow import Workflow

Id = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
Iban = Annotated[
    str, StringConstraints(pattern=r"^BY[0-9]{2}[A-Z]{4}[0-9]{4}[A-Z0-9]{16}$")
]
RecipientId = Annotated[str, StringConstraints(pattern=r"^[a-z-]{1,32}$")]
Password = Annotated[str, StringConstraints(min_length=12, max_length=256)]
Version = Annotated[int, Query(ge=0, le=9_223_372_036_854_775_807)]
BASE = Path(__file__).resolve().parents[1]
ASSETS = Path(__file__).with_name("static")
SESSION_COOKIE = "bbagent_mx_session"
logger = logging.getLogger(__name__)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Body):
    role: Literal["director", "accountant"]
    password: Password


class DraftInput(Body):
    payer_iban: Iban
    recipient_id: RecipientId
    amount: Annotated[str, StringConstraints(max_length=12)]
    purpose: Annotated[str, StringConstraints(max_length=1000)]

    def normalized(self) -> dict:
        return {**self.model_dump(), "purpose": validate_purpose(self.purpose)}


class RepeatInput(Body):
    source_payment_id: Id


class DraftVersion(Body):
    draft_version: Annotated[int, Field(ge=1, le=9_223_372_036_854_775_807)]


class SignInput(DraftVersion):
    signerId: int
    signType: Literal["OTP_SMS"]
    signature: Annotated[str, StringConstraints(pattern=r"^[0-9]{4}$")]


class ReviewInput(Body):
    approved: bool
    evidence_type: Literal["contract", "invoice", "payment_basis"]
    reference: Annotated[
        str, StringConstraints(pattern=r"^[a-zA-Z0-9А-Яа-яЁё._/-]{1,64}$")
    ]


def create_app(
    database_url: str,
    schema_dir: Path,
    secret: bytes,
    director_password: str,
    accountant_password: str | None = None,
    *,
    db_schema: str = "mx_demo",
    worker_delay: float = 0.75,
    start_worker: bool = True,
    secure_cookie: bool = False,
    kafka_bootstrap: str | None = None,
) -> FastAPI:
    if (
        len(secret) < 32
        or len(director_password) < 12
        or (
            accountant_password is not None
            and (
                len(accountant_password) < 12
                or accountant_password == director_password
            )
        )
    ):
        raise ValueError(
            "Configure a 32-byte MX demo secret and distinct passwords of at least 12 characters."
        )

    workflow = Workflow(Storage(database_url, db_schema), MxCodec(schema_dir), delay=worker_delay)
    payments = Payments(workflow, secret)
    state_lock = Lock()
    sessions: dict[str, tuple[Actor, str, datetime]] = {}
    inbox: dict[tuple[int, str], tuple[str, datetime]] = {}
    login_attempts: dict[str, tuple[int, datetime]] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        async def run_queue() -> None:
            while True:
                try:
                    processed = await asyncio.to_thread(workflow.advance_one)
                    await asyncio.sleep(0 if processed else 0.25)
                except (OSError, psycopg.Error) as error:
                    logger.error("MX worker will retry after %s", type(error).__name__)
                    await asyncio.sleep(1)

        tasks = [asyncio.create_task(run_queue())] if start_worker else []
        if kafka_bootstrap:
            tasks.append(
                asyncio.create_task(publish_events(workflow.storage, kafka_bootstrap))
            )
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(
        title="BBAgent MX demo",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.workflow = workflow
    app.state.payments = payments
    app.mount("/mx-assets", StaticFiles(directory=ASSETS), name="assets")

    @app.middleware("http")
    async def prevent_caching(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.exception_handler(PaymentError)
    async def on_payment_error(_: Request, error: PaymentError):
        return JSONResponse(
            {"code": error.code, "message": str(error)}, status_code=error.status
        )

    @app.exception_handler(RequestValidationError)
    async def on_invalid_request(_: Request, __: RequestValidationError):
        return JSONResponse(
            {"code": "INVALID_REQUEST", "message": "Проверьте поля и формат запроса."},
            status_code=422,
        )

    def session(request: Request) -> tuple[Actor, str, datetime]:
        token = request.cookies.get(SESSION_COOKIE)
        with state_lock:
            entry = sessions.get(token) if token is not None else None
        if entry is None or entry[2] <= datetime.now(UTC):
            raise PaymentError(401, "LOGIN_REQUIRED", "Войдите в тестовую сессию.")
        return entry

    def actor(request: Request) -> Actor:
        return session(request)[0]

    def writer(request: Request, x_csrf_token: Annotated[str, Header()]) -> Actor:
        user, token, _ = session(request)
        if not hmac.compare_digest(token.encode(), x_csrf_token.encode()):
            raise PaymentError(
                403, "CSRF_INVALID", "Обновите сессию и повторите запрос."
            )
        return user

    @app.get("/")
    def front_page():
        return FileResponse(ASSETS / "index.html")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.post("/api/demo/session")
    def login(request: Request, body: Login, response: Response):
        now = datetime.now(UTC)
        client = request.client.host if request.client else "unknown"
        with state_lock:
            for address in [
                address
                for address, (_, until) in login_attempts.items()
                if until <= now
            ]:
                del login_attempts[address]
            count, until = login_attempts.get(client, (0, now + timedelta(minutes=1)))
            if count >= 12:
                raise PaymentError(429, "LOGIN_LIMIT", "Повторите вход через минуту.")
            password = (
                director_password if body.role == "director" else accountant_password
            )
            if password is None or not hmac.compare_digest(
                password.encode(), body.password.encode()
            ):
                login_attempts[client] = (count + 1, until)
                raise PaymentError(401, "LOGIN_FAILED", "Неверная роль или пароль.")
            login_attempts.pop(client, None)
            for old in [old for old, (_, _, until) in sessions.items() if until <= now]:
                del sessions[old]
            old_token = request.cookies.get(SESSION_COOKIE)
            if old_token:
                sessions.pop(old_token, None)
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            can_sign = body.role == "director"
            user = Actor(
                DEMO_CLIENT_ID, DIRECTOR_ID if can_sign else ACCOUNTANT_ID, can_sign
            )
            sessions[token] = (user, csrf, now + timedelta(hours=4))
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=14_400,
            httponly=True,
            secure=secure_cookie,
            samesite="strict",
        )
        return {"csrf": csrf, "can_sign": can_sign, "user_id": user.user_id}

    @app.get("/api/demo/session")
    def current_session(request: Request):
        user, csrf, _ = session(request)
        return {"csrf": csrf, "can_sign": user.can_sign, "user_id": user.user_id}

    @app.delete("/api/demo/session", status_code=204)
    def logout(request: Request, response: Response, user: Actor = Depends(writer)):
        with state_lock:
            sessions.pop(request.cookies[SESSION_COOKIE], None)
            for key in [key for key in inbox if key[0] == user.user_id]:
                del inbox[key]
        response.delete_cookie(
            SESSION_COOKIE, httponly=True, secure=secure_cookie, samesite="strict"
        )

    @app.get("/api/demo/payment-inputs")
    def inputs(user: Actor = Depends(actor)):
        return payments.inputs(user)

    @app.get("/api/demo/payments")
    def list_payments(
        before: Version = 9_223_372_036_854_775_807,
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        user: Actor = Depends(actor),
    ):
        return payments.list_payments(user, before, limit)

    @app.post("/api/demo/payments", status_code=201)
    def create_payment(
        body: DraftInput | RepeatInput,
        x_idempotency_key: Annotated[UUID, Header()],
        user: Actor = Depends(writer),
    ):
        data = body.normalized() if isinstance(body, DraftInput) else body.model_dump()
        return payments.create(user, data, str(x_idempotency_key))

    @app.get("/api/demo/payments/{payment_id}")
    def get_payment(payment_id: Id, user: Actor = Depends(actor)):
        return payments.get(user, payment_id)

    @app.patch("/api/demo/payments/{payment_id}")
    def edit_payment(
        payment_id: Id,
        body: DraftInput,
        version: Version,
        user: Actor = Depends(writer),
    ):
        return payments.edit(user, payment_id, version, body.normalized())

    @app.post("/api/demo/payments/{payment_id}/cancel")
    def cancel_payment(
        payment_id: Id, body: DraftVersion, user: Actor = Depends(writer)
    ):
        return payments.cancel(user, payment_id, body.draft_version)

    @app.post("/api/demo/payments/{payment_id}/otp")
    def issue_code(payment_id: Id, body: DraftVersion, user: Actor = Depends(writer)):
        code, expires_at = payments.challenge(user, payment_id, body.draft_version)
        with state_lock:
            now = datetime.now(UTC)
            for key in [key for key, (_, ends) in inbox.items() if ends <= now]:
                del inbox[key]
            inbox[user.user_id, payment_id] = (code, expires_at)
        return {"expires_at": utc_text(expires_at)}

    @app.post("/api/demo/payments/{payment_id}/test-sms")
    def read_test_sms(payment_id: Id, user: Actor = Depends(writer)):
        require_signer(user)
        payments.get(user, payment_id)
        with state_lock:
            received = inbox.pop((user.user_id, payment_id), None)
        if received is None or received[1] <= datetime.now(UTC):
            raise PaymentError(
                404, "NO_TEST_MESSAGE", "Нет нового сообщения в тестовом SMS-приёмнике."
            )
        return {"code": received[0]}

    @app.post("/api/demo/payments/{payment_id}/sign")
    def sign(
        payment_id: Id,
        body: SignInput,
        x_idempotency_key: Annotated[UUID, Header()],
        user: Actor = Depends(writer),
    ):
        if body.signerId != user.user_id:
            raise PaymentError(
                403, "SIGNER_FORBIDDEN", "Подписант не соответствует текущей сессии."
            )
        result = payments.sign(
            user, payment_id, body.draft_version, body.signature, str(x_idempotency_key)
        )
        with state_lock:
            inbox.pop((user.user_id, payment_id), None)
        return result

    @app.post("/api/demo/payments/{payment_id}/review")
    def review(payment_id: Id, body: ReviewInput, user: Actor = Depends(writer)):
        return payments.review(
            user, payment_id, body.approved, body.reference, body.evidence_type
        )

    @app.get("/api/demo/payments/{payment_id}/mx/{version}")
    def download_mx(payment_id: Id, version: str, user: Actor = Depends(actor)):
        content = payments.xml(user, payment_id, version)
        filename = f"{version}-{payment_id}.xml"
        return Response(
            content,
            media_type="application/xml",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/api/demo/payments/{payment_id}/events")
    async def payment_events(
        request: Request,
        payment_id: Id,
        after: Version = 0,
        last_event_id: Annotated[
            int | None, Header(ge=0, le=9_223_372_036_854_775_807)
        ] = None,
    ):
        user, _, session_expires = session(request)
        await asyncio.to_thread(payments.get, user, payment_id)
        cursor = max(after, last_event_id or 0)

        async def stream():
            nonlocal cursor
            until = min(session_expires, datetime.now(UTC) + timedelta(seconds=20))
            while datetime.now(UTC) < until and not await request.is_disconnected():
                rows = await asyncio.to_thread(
                    payments.events, user, payment_id, cursor
                )
                for event in rows:
                    cursor = event["payload"]["state_version"]
                    yield f"id: {cursor}\ndata: {encode(event)}\n\n"
                if not rows:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(0.5)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.get("/api/demo/payments/{payment_id}/event-history")
    def event_history(payment_id: Id, after: Version = 0, user: Actor = Depends(actor)):
        return payments.events(user, payment_id, after)

    return app

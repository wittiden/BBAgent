import hmac
import json
import secrets
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from .domain import (
    REASONS,
    Actor,
    PaymentData,
    PaymentError,
    Status,
    amount_minor,
    money_text,
    utc_text,
)
from .events import events_after, transition
from .mx import PAIN, SCHEMA_NAMES
from .storage import (
    account_party,
    counterparty,
    document_digest,
    encode,
    owned_account,
    owned_payment,
    payment_data,
)
from .workflow import Workflow, add_mx, failure_reason, validate_requisites


def require_signer(actor: Actor) -> None:
    if not actor.can_sign:
        raise PaymentError(
            403, "SIGNER_FORBIDDEN", "Требуется пользователь с правом подписи."
        )


def require_draft(payment, version: int) -> None:
    if payment["status"] != Status.DRAFT or payment["draft_version"] != version:
        raise PaymentError(
            409, "DOCUMENT_VERSION_CONFLICT", "Документ изменился. Обновите карточку."
        )


def validate_draft(db, actor: Actor, data: PaymentData) -> None:
    if not validate_requisites(db, data):
        raise PaymentError(
            422, "INVALID_REQUISITES", "Проверьте IBAN, БИК и межбанковский маршрут."
        )
    reason = failure_reason(db, actor.client_id, data)
    if reason:
        raise PaymentError(422, reason, REASONS[reason])


def summarize(db, row) -> dict:
    event = db.execute(
        "SELECT envelope FROM payment_events WHERE payment_id = %s AND state_version = %s",
        (row["payment_id"], row["state_version"]),
    ).fetchone()
    data = payment_data(row)
    mx_versions = db.execute(
        "SELECT version FROM mx_messages WHERE payment_id = %s ORDER BY created_at, version LIMIT 4",
        (row["payment_id"],),
    ).fetchall()
    bookings = db.execute(
        """SELECT entry_type, amount_minor, booked_at FROM ledger
           WHERE payment_id = %s ORDER BY booked_at, entry_type LIMIT 4""",
        (row["payment_id"],),
    ).fetchall()
    return {
        **json.loads(event["envelope"])["payload"],
        "trace_id": row["trace_id"],
        "source_document_id": row["source_document_id"],
        "signed_by": row["signed_by"],
        "recipient_id": row["recipient_id"],
        "payment": asdict(data),
        "mx": [item["version"] for item in mx_versions],
        "bookings": [
            {
                "entry_type": item["entry_type"],
                "amount": money_text(item["amount_minor"]),
                "at": item["booked_at"],
            }
            for item in bookings
        ],
    }


class Payments:
    def __init__(self, workflow: Workflow, secret: bytes):
        self.workflow = workflow
        self.storage = workflow.storage
        self.secret = secret

    def _proof(self, data: object) -> bytes:
        return hmac.digest(self.secret, encode(data).encode("utf-8"), "sha256")

    def _repeat(self, db, actor: Actor, operation: str, key: str, fingerprint: bytes):
        row = db.execute(
            """SELECT fingerprint, payment_id FROM idempotency
               WHERE client_id = %s AND actor_id = %s AND operation = %s AND request_key = %s""",
            (actor.client_id, actor.user_id, operation, key),
        ).fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(row["fingerprint"], fingerprint):
            raise PaymentError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "Этот ключ уже использован для другого запроса.",
            )
        return summarize(db, owned_payment(db, actor, row["payment_id"]))

    def _remember(
        self,
        db,
        actor: Actor,
        operation: str,
        key: str,
        fingerprint: bytes,
        payment_id: str,
    ) -> None:
        db.execute(
            """INSERT INTO idempotency(client_id, actor_id, operation, request_key, fingerprint, payment_id)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (actor.client_id, actor.user_id, operation, key, fingerprint, payment_id),
        )

    def _draft_data(
        self, db, actor: Actor, body: dict, today: str
    ) -> tuple[PaymentData, str]:
        account = owned_account(db, actor.client_id, body["payer_iban"])
        recipient = counterparty(db, actor.client_id, body["recipient_id"])
        data = PaymentData(
            account_party(account),
            account_party(recipient),
            amount_minor(body["amount"]),
            body["purpose"],
            today,
        )
        return data, body["recipient_id"]

    def create(self, actor: Actor, body: dict, key: str) -> dict:
        fingerprint = self._proof(body)
        with self.storage.transaction(write=True) as db:
            prior = self._repeat(db, actor, "create", key, fingerprint)
            if prior is not None:
                return prior
            now = datetime.now(UTC)
            today = now.date().isoformat()
            source_id = None
            if body.get("source_payment_id"):
                source = owned_payment(db, actor, body["source_payment_id"])
                if source["status"] != Status.CREDITED:
                    raise PaymentError(
                        409,
                        "SOURCE_NOT_CREDITED",
                        "Для повтора выберите зачисленный платёж.",
                    )
                data = replace(payment_data(source), execution_date=today)
                recipient_id = source["recipient_id"]
                source_id = source["document_id"]
            else:
                data, recipient_id = self._draft_data(db, actor, body, today)
            validate_draft(db, actor, data)
            payment_id, trace_id = uuid4().hex, uuid4().hex
            db.execute(
                """INSERT INTO payments(payment_id, trace_id, client_id, created_by, recipient_id, data,
                       document_date, source_document_id, status)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    payment_id,
                    trace_id,
                    actor.client_id,
                    actor.user_id,
                    recipient_id,
                    encode(asdict(data)),
                    today,
                    source_id,
                    Status.DRAFT,
                ),
            )
            transition(
                db, owned_payment(db, actor, payment_id), Status.DRAFT, utc_text(now)
            )
            self._remember(db, actor, "create", key, fingerprint, payment_id)
            return summarize(db, owned_payment(db, actor, payment_id))

    def edit(self, actor: Actor, payment_id: str, version: int, body: dict) -> dict:
        with self.storage.transaction(write=True) as db:
            payment = owned_payment(db, actor, payment_id)
            require_draft(payment, version)
            data, recipient_id = self._draft_data(
                db, actor, body, payment_data(payment).execution_date
            )
            validate_draft(db, actor, data)
            db.execute(
                """UPDATE payments SET recipient_id = %s, data = %s, draft_version = draft_version + 1
                   WHERE payment_id = %s""",
                (recipient_id, encode(asdict(data)), payment_id),
            )
            db.execute("DELETE FROM challenges WHERE payment_id = %s", (payment_id,))
            transition(db, payment, Status.DRAFT, utc_text(datetime.now(UTC)))
            return summarize(db, owned_payment(db, actor, payment_id))

    def cancel(self, actor: Actor, payment_id: str, version: int) -> dict:
        with self.storage.transaction(write=True) as db:
            payment = owned_payment(db, actor, payment_id)
            require_draft(payment, version)
            db.execute("DELETE FROM challenges WHERE payment_id = %s", (payment_id,))
            transition(db, payment, Status.CANCELLED, utc_text(datetime.now(UTC)))
            return summarize(db, owned_payment(db, actor, payment_id))

    def challenge(
        self, actor: Actor, payment_id: str, version: int
    ) -> tuple[str, datetime]:
        require_signer(actor)
        with self.storage.transaction(write=True) as db:
            payment = owned_payment(db, actor, payment_id)
            require_draft(payment, version)
            validate_draft(db, actor, payment_data(payment))
            active = db.execute(
                "SELECT expires_at FROM challenges WHERE payment_id = %s", (payment_id,)
            ).fetchone()
            now = datetime.now(UTC)
            if (
                active
                and active["expires_at"] > (now + timedelta(seconds=105)).timestamp()
            ):
                raise PaymentError(
                    429,
                    "OTP_RECENTLY_SENT",
                    "Повторная выдача кода доступна через 15 секунд.",
                )
            code = f"{secrets.randbelow(10_000):04d}"
            expires = now + timedelta(minutes=2)
            db.execute(
                """INSERT INTO challenges(payment_id, actor_id, draft_version, digest, proof, expires_at)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT(payment_id) DO UPDATE SET actor_id = excluded.actor_id,
                       draft_version = excluded.draft_version, digest = excluded.digest, proof = excluded.proof,
                       expires_at = excluded.expires_at, attempts = 0""",
                (
                    payment_id,
                    actor.user_id,
                    version,
                    document_digest(payment),
                    self._proof([payment_id, version, actor.user_id, code]),
                    expires.timestamp(),
                ),
            )
        return code, expires

    def sign(
        self, actor: Actor, payment_id: str, version: int, code: str, key: str
    ) -> dict:
        require_signer(actor)
        fingerprint = self._proof([payment_id, version, code])
        with self.storage.transaction(write=True) as db:
            prior = self._repeat(db, actor, "sign", key, fingerprint)
            if prior is not None:
                return prior
            payment = owned_payment(db, actor, payment_id)
            require_draft(payment, version)
            challenge = db.execute(
                """SELECT * FROM challenges WHERE payment_id = %s AND actor_id = %s AND draft_version = %s""",
                (payment_id, actor.user_id, version),
            ).fetchone()
            now = datetime.now(UTC)
            digest = document_digest(payment)
            if (
                challenge is None
                or challenge["expires_at"] <= now.timestamp()
                or challenge["attempts"] >= 5
                or not hmac.compare_digest(challenge["digest"], digest)
            ):
                raise PaymentError(
                    422,
                    "OTP_UNAVAILABLE",
                    "Запросите новый код для этой версии документа.",
                )
            if not hmac.compare_digest(
                challenge["proof"],
                self._proof([payment_id, version, actor.user_id, code]),
            ):
                db.execute(
                    "UPDATE challenges SET attempts = attempts + 1 WHERE payment_id = %s",
                    (payment_id,),
                )
            else:
                return self._submit(db, actor, payment, now, digest, key, fingerprint)
        raise PaymentError(422, "OTP_INVALID", "Неверный код подтверждения.")

    def _submit(self, db, actor, payment, now, digest, key, fingerprint) -> dict:
        payment_id = payment["payment_id"]
        data = payment_data(payment)
        validate_draft(db, actor, data)
        at = utc_text(now)
        add_mx(
            db,
            payment_id,
            PAIN,
            at,
            self.workflow.codec.initiation(data, payment_id, at),
        )
        db.execute(
            "UPDATE payments SET signed_at = %s, signed_by = %s, signed_digest = %s WHERE payment_id = %s",
            (at, actor.user_id, digest, payment_id),
        )
        db.execute("DELETE FROM challenges WHERE payment_id = %s", (payment_id,))
        transition(db, payment, Status.SIGNED, at)
        self.workflow.enqueue(db, payment_id, "ABS_VALIDATE", now)
        self._remember(db, actor, "sign", key, fingerprint, payment_id)
        return summarize(db, owned_payment(db, actor, payment_id))

    def review(
        self,
        actor: Actor,
        payment_id: str,
        decision: bool,
        reference: str,
        evidence_type: str,
    ) -> dict:
        require_signer(actor)
        with self.storage.transaction(write=True) as db:
            payment = owned_payment(db, actor, payment_id)
            if payment["status"] != Status.HELD:
                raise PaymentError(
                    409,
                    "PAYMENT_NOT_HELD",
                    "Платёж уже обработан или ещё проходит проверку.",
                )
            now = datetime.now(UTC)
            prior = db.execute(
                "SELECT payment_id FROM review_actions WHERE payment_id = %s",
                (payment_id,),
            ).fetchone()
            if prior is not None:
                raise PaymentError(
                    409,
                    "REVIEW_ALREADY_RECORDED",
                    "Решение по документам уже записано.",
                )
            db.execute(
                """INSERT INTO review_actions(payment_id, actor_id, decision, evidence_type, reference, reviewed_at)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (
                    payment_id,
                    actor.user_id,
                    int(decision),
                    evidence_type,
                    reference,
                    utc_text(now),
                ),
            )
            if decision:
                self.workflow.enqueue(db, payment_id, "ABS_APPROVE", now)
            else:
                transition(
                    db,
                    payment,
                    Status.REJECTED,
                    utc_text(now),
                    reason="DOCUMENTS_REJECTED",
                    stage="АБС",
                )
            return summarize(db, owned_payment(db, actor, payment_id))

    def get(self, actor: Actor, payment_id: str) -> dict:
        with self.storage.transaction() as db:
            return summarize(db, owned_payment(db, actor, payment_id))

    def list_payments(self, actor: Actor, before: int, limit: int) -> list[dict]:
        with self.storage.transaction() as db:
            rows = db.execute(
                """SELECT * FROM payments WHERE client_id = %s AND document_id < %s
                   ORDER BY document_id DESC LIMIT %s""",
                (actor.client_id, before, limit),
            ).fetchall()
            return [summarize(db, row) for row in rows]

    def by_document(self, actor: Actor, document_id: int) -> dict:
        with self.storage.transaction() as db:
            row = db.execute(
                "SELECT * FROM payments WHERE client_id = %s AND document_id = %s",
                (actor.client_id, document_id),
            ).fetchone()
            if row is None:
                raise PaymentError(404, "PAYMENT_NOT_FOUND", "Платёж не найден.")
            return summarize(db, row)

    def inputs(self, actor: Actor) -> dict:
        with self.storage.transaction() as db:
            accounts = db.execute(
                "SELECT owner, iban, bic, balance_minor FROM accounts WHERE client_id = %s ORDER BY iban LIMIT 100",
                (actor.client_id,),
            ).fetchall()
            recipients = db.execute(
                """SELECT c.id, a.owner, a.iban, a.bic FROM counterparties c JOIN accounts a ON a.iban = c.iban
                   WHERE c.client_id = %s ORDER BY c.id LIMIT 100""",
                (actor.client_id,),
            ).fetchall()
        return {
            "accounts": [
                {
                    "name": row["owner"],
                    "iban": row["iban"],
                    "bic": row["bic"],
                    "balance": money_text(row["balance_minor"]),
                }
                for row in accounts
            ],
            "recipients": [
                {
                    "id": row["id"],
                    "name": row["owner"],
                    "iban": row["iban"],
                    "bic": row["bic"],
                }
                for row in recipients
            ],
        }

    def events(self, actor: Actor, payment_id: str, after: int) -> list[dict]:
        with self.storage.transaction() as db:
            owned_payment(db, actor, payment_id)
            return events_after(db, payment_id, after)

    def xml(self, actor: Actor, payment_id: str, version: str) -> bytes:
        if version not in SCHEMA_NAMES:
            raise PaymentError(404, "MX_NOT_FOUND", "Сообщение MX не найдено.")
        with self.storage.transaction() as db:
            owned_payment(db, actor, payment_id)
            result = db.execute(
                "SELECT xml FROM mx_messages WHERE payment_id = %s AND version = %s",
                (payment_id, version),
            ).fetchone()
            if result is None:
                raise PaymentError(
                    404, "MX_NOT_FOUND", "Сообщение MX ещё не сформировано."
                )
            return result["xml"]

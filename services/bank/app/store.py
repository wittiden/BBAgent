from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hmac import compare_digest
from pathlib import Path
from secrets import randbelow
from typing import Any
from uuid import UUID, uuid4

import psycopg
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.errors import BankError
from app.mx.domain import utc_text
from app.mx.engine import MxEngine

ROOT = Path(__file__).resolve().parent
DEFAULT_SEED_PATH = ROOT / "data" / "seed.json"
DEFAULT_TEST_DB_URL = "postgresql://knowledge:knowledge_dev@127.0.0.1:5434/knowledge"

_IBAN_RE = re.compile(r"\bBY\d{2}[A-Z0-9]{4,28}\b")
_PHONE_RE = re.compile(r"(?:\+?375|80)[\s\-()]?\d{2}[\s\-()]?\d{3}[\s\-()]?\d{2}[\s\-()]?\d{2}")
_UNP_RE = re.compile(r"(?i)(УНП|UNP)\s*[:=#]?\s*(\d{9})")
_SENSITIVE_KEYS = frozenset(
    {
        "iban",
        "account",
        "account_number",
        "accountnumber",
        "unp",
        "phone",
        "signature",
        "otp",
        "password",
        "token",
        "authorization",
        "common_columns_customer_unp",
        "common_columns_contragent_identification_number",
        "common_columns_customer_account",
        "common_columns_contragent_account",
    }
)


def mask_pii_text(value: str) -> str:
    """Mask IBANs, Belarusian UNPs, and phone numbers in log strings."""
    masked = _IBAN_RE.sub(lambda m: f"{m.group(0)[:4]}…{m.group(0)[-4:]}", value)
    masked = _UNP_RE.sub(lambda m: f"{m.group(1)} ***{m.group(2)[-3:]}", masked)
    masked = _PHONE_RE.sub(lambda m: f"***{re.sub(r'\\D', '', m.group(0))[-4:]}", masked)
    return masked


def mask_pii(payload: Any) -> Any:
    """Recursively mask sensitive PII fields (IBAN, UNP, phone, secrets) for structured logs."""
    if isinstance(payload, dict):
        out: dict[str, Any] = {}
        for k, v in payload.items():
            if str(k).lower() in _SENSITIVE_KEYS and v is not None:
                s = str(v)
                if len(s) > 6:
                    out[k] = f"{s[:2]}…{s[-4:]}"
                else:
                    out[k] = "***"
            else:
                out[k] = mask_pii(v)
        return out
    if isinstance(payload, list):
        return [mask_pii(item) for item in payload]
    if isinstance(payload, str):
        return mask_pii_text(payload)
    return payload


def fault_injection_enabled() -> bool:
    return os.getenv("BANK_ALLOW_FAULT_INJECTION", "false").strip().lower() in {"1", "true", "yes", "on"}


def normalize_pg_url(raw_url: str | None) -> str:
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("BANK_DB_URL must be set to a postgresql:// DSN")
    if url.lower().startswith("sqlite"):
        raise ValueError("SQLite is not supported; BANK_DB_URL must use postgresql://")
    if url.startswith("postgresql+psycopg://"):
        url = "postgresql://" + url[len("postgresql+psycopg://") :]
    elif url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if not url.startswith("postgresql://"):
        raise ValueError("BANK_DB_URL must start with postgresql://")
    return url

STATUS_DRAFT = {
    "id": 17000,
    "name": "Черновик",
    "businessDescription": None,
    "iconName": "Warning",
    "statusColor": "#F5A623",
}
STATUS_READY = {
    "id": 17010,
    "name": "Готов к подписанию",
    "businessDescription": None,
    "iconName": "InProgress",
    "statusColor": "#F5A623",
}
STATUS_SECOND_SIGNATURE = {
    "id": 17015,
    "name": "Требуется вторая подпись",
    "businessDescription": None,
    "iconName": "Warning",
    "statusColor": "#F5A623",
}
STATUS_ACCEPTED = {
    "id": 17020,
    "name": "Принят банком",
    "businessDescription": None,
    "iconName": "InProgress",
    "statusColor": "#2B7DE9",
}
STATUS_EXECUTED = {
    "id": 17041,
    "name": "Исполнен",
    "businessDescription": None,
    "iconName": "Success",
    "statusColor": "#21A19A",
}
STATUS_REJECTED = {
    "id": 17042,
    "name": "Отклонен",
    "businessDescription": None,
    "iconName": "Error",
    "statusColor": "#E53E3E",
}
STATUS_CANCELLED = {
    "id": 17043,
    "name": "Отменён",
    "businessDescription": None,
    "iconName": "Error",
    "statusColor": "#6B7280",
}

EDITABLE_ATTRIBUTES = {
    "PAYMENT_TYPE",
    "PAYMENT_URGENCY",
    "CHARGES_TYPE",
    "COMMON_COLUMNS_DOC_DATE",
    "COMMON_COLUMNS_DOC_NUMBER",
    "COMMON_COLUMNS_CUSTOMER_ACCOUNT",
    "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE",
    "COMMON_COLUMNS_AMOUNT",
    "PAYMENT_PURPOSE",
    "COMMON_COLUMNS_CONTRAGENT",
    "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER",
    "COMMON_COLUMNS_CONTRAGENT_ACCOUNT",
    "CONTRAGENT_BANK_NAME",
    "COMMON_COLUMNS_CONTRAGENT_BANK_BIC",
    "COMMON_COLUMNS_CONTRAGENT_BANK_COUNTRY_CODE",
    "MIN_BALANCE",
}
READ_ONLY_ATTRIBUTES = {
    "COMMON_COLUMNS_CUSTOMER_UNP",
    "COMMON_COLUMNS_DATE_RECEIVED",
    "COMMON_COLUMNS_DATE_EXECUTION",
    "COMMON_COLUMNS_DOC_REFERENCE",
}
REQUIRED_ATTRIBUTES = {
    "PAYMENT_TYPE": "Вид платежа",
    "PAYMENT_URGENCY": "Очередность платежа",
    "CHARGES_TYPE": "Оплата банковских комиссий",
    "COMMON_COLUMNS_DOC_DATE": "Дата документа",
    "COMMON_COLUMNS_DOC_NUMBER": "Номер документа",
    "COMMON_COLUMNS_CUSTOMER_ACCOUNT": "Счет списания",
    "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE": "Валюта",
    "COMMON_COLUMNS_AMOUNT": "Сумма",
    "PAYMENT_PURPOSE": "Назначение платежа",
    "COMMON_COLUMNS_CONTRAGENT": "Получатель",
    "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER": "УНП получателя",
    "COMMON_COLUMNS_CONTRAGENT_ACCOUNT": "Счет получателя",
    "CONTRAGENT_BANK_NAME": "Банк получателя",
    "COMMON_COLUMNS_CONTRAGENT_BANK_BIC": "БИК получателя",
    "COMMON_COLUMNS_CONTRAGENT_BANK_COUNTRY_CODE": "Код страны банка получателя",
}
CURRENCY_ALPHA = {"933": "BYN", "840": "USD", "978": "EUR", "643": "RUB"}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _money(value: str | Decimal) -> Decimal:
    raw = str(value)
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", raw):
        raise BankError(
            422,
            "INVALID_AMOUNT",
            "Сумма должна передаваться десятичной строкой не более чем с двумя знаками после запятой",
        )
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise BankError(422, "INVALID_AMOUNT", "Сумма должна быть десятичным числом") from exc
    exponent = amount.as_tuple().exponent
    if not amount.is_finite() or amount <= 0 or not isinstance(exponent, int) or exponent < -2:
        raise BankError(
            422,
            "INVALID_AMOUNT",
            "Сумма должна быть положительной и содержать не более двух знаков после запятой",
        )
    return amount.quantize(Decimal("0.01"))


def format_money(value: Decimal | str) -> str:
    return f"{Decimal(str(value)).quantize(Decimal('0.01')):.2f}"


def non_negative_money(value: str | Decimal, *, code: str = "INVALID_AMOUNT") -> Decimal:
    raw = str(value).strip()
    if not re.fullmatch(r"\d+(?:\.\d{1,2})?", raw):
        raise BankError(
            422,
            code,
            "Сумма должна передаваться неотрицательной десятичной строкой не более чем с двумя знаками после запятой",
        )
    try:
        amount = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise BankError(422, code, "Сумма должна быть десятичным числом") from exc
    if not amount.is_finite() or amount < 0:
        raise BankError(422, code, "Сумма не может быть отрицательной")
    return amount.quantize(Decimal("0.01"))


_RU_SUFFIXES = (
    "иями",
    "ями",
    "ами",
    "ого",
    "ему",
    "ыми",
    "ими",
    "ее",
    "ие",
    "ые",
    "ое",
    "ей",
    "ий",
    "ой",
    "ем",
    "им",
    "ым",
    "ом",
    "ам",
    "ям",
    "ах",
    "ях",
    "ую",
    "юю",
    "ая",
    "яя",
    "ою",
    "ею",
    "ов",
    "ев",
    "а",
    "я",
    "о",
    "е",
    "и",
    "ы",
    "у",
    "ю",
    "ь",
)


def _normalize_ru_text(text: str) -> str:
    return text.casefold().replace("ё", "е")


def _stem_ru_word(word: str) -> str:
    for suffix in _RU_SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    return word


def text_matches(query: str, haystack: str) -> bool:
    """Case-insensitive substring and lightweight Russian stem matching."""
    q_norm = _normalize_ru_text(query).strip()
    if not q_norm:
        return True
    h_norm = _normalize_ru_text(haystack)
    if q_norm in h_norm:
        return True
    q_tokens = re.findall(r"[a-zа-я0-9]+", q_norm)
    if not q_tokens:
        return False
    h_tokens = re.findall(r"[a-zа-я0-9]+", h_norm)
    h_stems = [_stem_ru_word(tok) for tok in h_tokens]
    for q_tok in q_tokens:
        q_stem = _stem_ru_word(q_tok)
        matched = any(
            q_tok in h_tok
            or (len(q_stem) >= 3 and (q_stem == h_stem or h_tok.startswith(q_stem)))
            for h_tok, h_stem in zip(h_tokens, h_stems, strict=True)
        )
        if not matched:
            return False
    return True


def _status(value: dict[str, Any] | None) -> dict[str, Any]:
    return dict(value or STATUS_DRAFT)


class BankStore:
    """PostgreSQL-backed deterministic bank simulator; there is no user/session identity."""

    def __init__(
        self,
        database_url: str | None = None,
        seed_path: str | Path | None = None,
        otp_code: str | None = None,
        *,
        schema_name: str | None = None,
        drop_schema_on_close: bool = False,
    ) -> None:
        raw_url = database_url if database_url is not None else os.getenv("BANK_DB_URL", "")
        self.database_url = normalize_pg_url(raw_url)
        self.schema_name = schema_name
        self.drop_schema_on_close = drop_schema_on_close
        self.seed_path = Path(seed_path or os.getenv("BANK_SEED_PATH", str(DEFAULT_SEED_PATH)))
        allow_mock_otp = os.getenv("BANK_ALLOW_MOCK_OTP", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        mock_otp_code = os.getenv("BANK_OTP_MOCK_CODE", "0000").strip()
        if allow_mock_otp and not re.fullmatch(r"[0-9]{4}", mock_otp_code):
            raise ValueError("BANK_OTP_MOCK_CODE must contain exactly four digits")
        self.mock_otp_enabled = allow_mock_otp
        self.mock_otp_code = mock_otp_code if allow_mock_otp else None
        live_sms = os.getenv("BANK_SMS_REQUIRED", "").strip().lower() in {"1", "true", "yes", "on"}
        if otp_code is not None:
            self.otp_code = otp_code
        elif self.mock_otp_code is not None:
            # Demo fallback: the challenge always uses the known mock code, even in live-SMS mode.
            self.otp_code = self.mock_otp_code
        elif live_sms:
            self.otp_code = None
        else:
            self.otp_code = os.getenv("BANK_OTP_CODE", "1234")
        self.otp_ttl_seconds = max(1, int(os.getenv("BANK_OTP_TTL_SECONDS", "300")))
        self.mx = MxEngine()
        self._seed = json.loads(self.seed_path.read_text(encoding="utf-8"))
        self.clients = {int(client["id"]): client for client in self._seed["clients"]}
        self.counterparties = {
            item["counterparty_id"]: item for item in self._seed["counterparties"]
        }
        self.client_counterparty_ids = {
            int(key): value for key, value in self._seed["client_counterparties"].items()
        }
        self.obligations = {
            int(key): value for key, value in self._seed.get("obligations", {}).items()
        }
        if self.schema_name:
            if not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", self.schema_name):
                raise ValueError(f"Invalid PostgreSQL schema name: {self.schema_name}")
            with psycopg.connect(self.database_url, autocommit=True) as init_conn:
                init_conn.execute(f"CREATE SCHEMA IF NOT EXISTS {self.schema_name}")

        schema = self.schema_name

        def _configure_conn(conn: Connection[Any]) -> None:
            if schema:
                conn.execute(f"SET search_path TO {schema}, public")
                conn.commit()

        self.pool: ConnectionPool[Any] = ConnectionPool(
            conninfo=self.database_url,
            min_size=1,
            max_size=10,
            kwargs={"row_factory": dict_row},
            configure=_configure_conn if schema else None,
            open=True,
        )
        with self._transaction() as db:
            db.execute("SELECT pg_advisory_xact_lock(73910421)")
            self._create_schema(db)
            if not db.execute("SELECT value FROM metadata WHERE key='seeded'").fetchone():
                self._seed_in_tx(db)

    def close(self) -> None:
        self.pool.close()
        if self.drop_schema_on_close and self.schema_name:
            with psycopg.connect(self.database_url, autocommit=True) as conn:
                conn.execute(f"DROP SCHEMA IF EXISTS {self.schema_name} CASCADE")

    def _create_schema(self, db: Connection[Any]) -> None:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS accounts (
                account_number TEXT PRIMARY KEY,
                client_id BIGINT NOT NULL,
                currency_code TEXT NOT NULL,
                balance TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_accounts_client ON accounts(client_id);
            CREATE TABLE IF NOT EXISTS documents (
                id BIGSERIAL PRIMARY KEY,
                client_id BIGINT NOT NULL,
                doc_type TEXT NOT NULL,
                attributes TEXT NOT NULL,
                status TEXT NOT NULL,
                customer_creator_id BIGINT NOT NULL,
                post_client_creator_id BIGINT,
                service_type TEXT NOT NULL,
                is_favorite INTEGER NOT NULL DEFAULT 0,
                signatures TEXT NOT NULL DEFAULT '[]',
                required_signatures INTEGER NOT NULL DEFAULT 1,
                version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                signed_at TEXT,
                UNIQUE(client_id, id)
            );
            CREATE INDEX IF NOT EXISTS ix_documents_client_date ON documents(client_id, id);
            CREATE TABLE IF NOT EXISTS idempotency (
                key TEXT PRIMARY KEY,
                operation TEXT NOT NULL,
                request_hash TEXT NOT NULL,
                status_code INTEGER NOT NULL,
                response TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS otp_challenges (
                challenge_id TEXT PRIMARY KEY,
                client_id BIGINT NOT NULL,
                document_id BIGINT NOT NULL,
                signer_id BIGINT NOT NULL,
                document_version INTEGER NOT NULL,
                code_hash TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                consumed_at TEXT
            );
            CREATE INDEX IF NOT EXISTS ix_otp_document_signer
                ON otp_challenges(client_id,document_id,signer_id,issued_at);
            CREATE TABLE IF NOT EXISTS faults (
                operation TEXT PRIMARY KEY,
                status_code INTEGER NOT NULL,
                remaining INTEGER NOT NULL,
                message TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit_events (
                id BIGSERIAL PRIMARY KEY,
                request_id TEXT NOT NULL,
                run_id TEXT,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                client_id BIGINT,
                document_id BIGINT,
                rule_ids TEXT NOT NULL DEFAULT '[]',
                timestamp TEXT NOT NULL,
                details TEXT NOT NULL
            );
            ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS run_id TEXT;
            ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS rule_ids TEXT NOT NULL DEFAULT '[]';
            CREATE TABLE IF NOT EXISTS transactions (
                id TEXT PRIMARY KEY,
                document_id BIGINT NOT NULL UNIQUE,
                client_id BIGINT NOT NULL,
                account_number TEXT NOT NULL,
                direction TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency_code TEXT NOT NULL,
                counterparty TEXT,
                purpose TEXT,
                transaction_date TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_transactions_account_date
                ON transactions(account_number, transaction_date);
            """
        )
        self.mx.create_schema(db)

    @contextmanager
    def _transaction(self) -> Iterator[Connection[Any]]:
        with self.pool.connection() as conn:
            with conn.transaction():
                yield conn

    def _now(self, db: Connection[Any]) -> datetime:
        current_date = date.fromisoformat(self.today(db))
        return datetime.combine(current_date, datetime.now(UTC).time(), tzinfo=UTC)

    def today(self, db: Connection[Any] | None = None) -> str:
        if db is None:
            with self.pool.connection() as conn:
                return self.today(conn)
        row = db.execute("SELECT value FROM metadata WHERE key='today'").fetchone()
        return row["value"] if row else self._seed["as_of"]

    def set_today(self, value: date) -> dict[str, str]:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO metadata(key,value) VALUES('today',%s) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (value.isoformat(),),
            )
        return {"today": value.isoformat()}

    def _seed_in_tx(self, db: Connection[Any]) -> None:
        self.mx.clear_state(db)
        for table in (
            "transactions",
            "audit_events",
            "otp_challenges",
            "idempotency",
            "faults",
            "documents",
            "accounts",
        ):
            db.execute(f"DELETE FROM {table}")
        db.execute("DELETE FROM metadata")
        for account in self._seed["accounts"]:
            db.execute(
                "INSERT INTO accounts(account_number,client_id,currency_code,balance) VALUES(%s,%s,%s,%s)",
                (
                    account["account_number"],
                    int(account["client_id"]),
                    str(account.get("currency_code", "933")),
                    format_money(account.get("balance", "0")),
                ),
            )
        for item in self._seed["documents"]:
            doc = item["document"]
            attrs = {
                entry["enumName"]: entry.get("value") for entry in doc.get("attributes", [])
            }
            direction = str(attrs.get("COMMON_COLUMNS_DIRECTION", "OUT")).upper()
            db.execute(
                """INSERT INTO documents
                (id,client_id,doc_type,attributes,status,customer_creator_id,
                 post_client_creator_id,service_type,is_favorite,signatures,
                 required_signatures,version,created_at,signed_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    int(doc["id"]),
                    int(item["client_id"]),
                    str(doc.get("docType", "PAYDOCBY")),
                    _json(attrs),
                    _json(doc.get("status", STATUS_EXECUTED)),
                    int(doc.get("customerCreatorId", 30700047)),
                    doc.get("postClientCreatorId"),
                    str(doc.get("serviceType", "MOBILE_CLIENT")),
                    int(bool(doc.get("isFavorite", False))),
                    "[]",
                    1,
                    1,
                    str(attrs.get("COMMON_COLUMNS_DOC_DATE", self._seed["as_of"])),
                    None,
                ),
            )
            if int(doc.get("status", {}).get("id", 0)) == STATUS_EXECUTED["id"]:
                amount = attrs.get("COMMON_COLUMNS_AMOUNT")
                account = attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT")
                if amount and account:
                    db.execute(
                        """INSERT INTO transactions
                        (id,document_id,client_id,account_number,direction,amount,
                         currency_code,counterparty,purpose,transaction_date)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT DO NOTHING""",
                        (
                            str(uuid4()),
                            int(doc["id"]),
                            int(item["client_id"]),
                            account,
                            direction,
                            format_money(amount),
                            str(attrs.get("COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE", "933")),
                            attrs.get("COMMON_COLUMNS_CONTRAGENT"),
                            attrs.get("PAYMENT_PURPOSE"),
                            str(
                                attrs.get("COMMON_COLUMNS_DATE_EXECUTION")
                                or attrs.get("COMMON_COLUMNS_DOC_DATE")
                                or self._seed["as_of"]
                            ),
                        ),
                    )
        db.execute(
            "SELECT setval(pg_get_serial_sequence('documents', 'id'), COALESCE((SELECT MAX(id) FROM documents), 0) + 1, false)"
        )
        db.execute("INSERT INTO metadata(key,value) VALUES('today',%s)", (self._seed["as_of"],))
        db.execute("INSERT INTO metadata(key,value) VALUES('seeded','1')")

    def reset(self, scenario: str = "archive") -> dict[str, Any]:
        scenario_balance = self._scenario_balance(scenario) if scenario != "archive" else None
        with self._transaction() as db:
            self._seed_in_tx(db)
            if scenario_balance is not None:
                self._apply_scenario_in_tx(db, scenario, scenario_balance)
            today = self.today(db)
        return {
            "scenario": scenario,
            "today": today,
            "accounts": len(self._seed["accounts"]),
            "documents": len(self._seed["documents"]),
        }

    def apply_scenario(self, scenario: str) -> dict[str, Any]:
        balance = self._scenario_balance(scenario)
        with self._transaction() as db:
            return self._apply_scenario_in_tx(db, scenario, balance)

    @staticmethod
    def _scenario_balance(scenario: str) -> str:
        amounts = {"S4": "3000.00", "S5_2000": "2000.00", "S5_1999": "1999.00", "S7_800": "800.00"}
        if scenario not in amounts:
            raise BankError(400, "INVALID_SCENARIO", f"Неизвестный сценарий: {scenario}")
        return amounts[scenario]

    def _apply_scenario_in_tx(self, db: Connection[Any], scenario: str, balance: str) -> dict[str, Any]:
        account_number = next(
            account["account_number"]
            for account in self._seed["accounts"]
            if int(account["client_id"]) == 2000000020
        )
        db.execute(
            "UPDATE accounts SET balance=%s WHERE account_number=%s", (balance, account_number)
        )
        db.execute("DELETE FROM transactions WHERE account_number=%s", (account_number,))
        db.execute(
            "INSERT INTO metadata(key,value) VALUES('scenario',%s) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (scenario,),
        )
        return {"scenario": scenario, "accountNumber": account_number, "balance": balance}

    def inject_fault(
        self, operation: str, status_code: int, count: int, message: str
    ) -> dict[str, Any]:
        with self._transaction() as db:
            db.execute(
                """INSERT INTO faults(operation,status_code,remaining,message) VALUES(%s,%s,%s,%s)
                ON CONFLICT(operation) DO UPDATE SET status_code=excluded.status_code,
                remaining=excluded.remaining,message=excluded.message""",
                (operation, status_code, count, message),
            )
        return {"operation": operation, "statusCode": status_code, "count": count}

    def clear_faults(self) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM faults")

    def _consume_fault_in_tx(self, db: Connection[Any], operation: str) -> None:
        if not fault_injection_enabled():
            return
        row = db.execute(
            "SELECT status_code,remaining,message FROM faults WHERE operation IN (%s, '*') "
            "ORDER BY CASE WHEN operation=%s THEN 0 ELSE 1 END LIMIT 1",
            (operation, operation),
        ).fetchone()
        if row is None:
            return
        key_row = db.execute(
            "SELECT operation FROM faults WHERE operation IN (%s, '*') "
            "ORDER BY CASE WHEN operation=%s THEN 0 ELSE 1 END LIMIT 1",
            (operation, operation),
        ).fetchone()
        db.execute(
            "UPDATE faults SET remaining=remaining-1 WHERE operation=%s",
            (key_row["operation"],),
        )
        db.execute(
            "DELETE FROM faults WHERE operation=%s AND remaining<=0", (key_row["operation"],)
        )
        raise BankError(int(row["status_code"]), "MOCK_FAULT", str(row["message"]))

    def consume_fault(self, operation: str) -> None:
        err: BankError | None = None
        with self._transaction() as db:
            try:
                self._consume_fault_in_tx(db, operation)
            except BankError as exc:
                err = exc
        if err is not None:
            raise err

    def client(self, client_id: int) -> dict[str, Any]:
        client = self.clients.get(client_id)
        if client is None:
            raise BankError(404, "CLIENT_NOT_FOUND", f"Клиент с id={client_id} не найден")
        return json.loads(_json(client))

    def preferred_debit_accounts(self, client_id: int) -> frozenset[str]:
        return frozenset(self._seed.get("preferred_debit_accounts", {}).get(str(client_id), []))

    def forecast_source_gaps(self, client_id: int, account_ids: list[str]) -> list[str]:
        rows = [
            account for account in self._seed["accounts"]
            if account["client_id"] == client_id and account["account_number"] in account_ids
        ]
        gaps = []
        if "archive_balance_as_of" in self._seed and self._seed["archive_balance_as_of"] is None:
            gaps.append("Дата исходных остатков в архиве не указана. Дата расчёта задана часами симулятора.")
        if any(account.get("simulated_balance") for account in rows):
            gaps.append("По части счетов нет исходного остатка. В расчёте для них используется баланс симулятора.")
        if any(account.get("assumed_currency") for account in rows):
            gaps.append("По части счетов нет исходной валюты. BYN используется как допущение симулятора.")
        return gaps

    def client_counterparties(
        self, client_id: int, *, name: str | None = None, unp: str | None = None
    ) -> list[dict[str, Any]]:
        self.client(client_id)
        ids = self.client_counterparty_ids.get(client_id, [])
        result = [self.counterparties[item] for item in ids if item in self.counterparties]
        if name:
            query = name.casefold().strip()
            result = [cp for cp in result if query in cp["name"].casefold()]
        if unp:
            result = [cp for cp in result if cp["unp"] == unp]
        return json.loads(_json(result))

    def account(self, account_number: str) -> dict[str, Any]:
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT account_number,client_id,currency_code,balance FROM accounts WHERE account_number=%s",
                (account_number,),
            ).fetchone()
        if row is None:
            self._validate_iban(account_number)
            raise BankError(404, "ACCOUNT_NOT_FOUND", f"Счет {account_number} не найден")
        return row

    def _validate_iban(self, iban: str) -> None:
        if not re.fullmatch(r"BY[A-Z0-9]{26}", iban):
            raise BankError(400, "INVALID_IBAN", "Некорректный формат IBAN")
        with self.pool.connection() as db:
            known = {
                row["account_number"]
                for row in db.execute("SELECT account_number FROM accounts")
            }
        known.update(cp["account"] for cp in self.counterparties.values())
        # Organizer-provided fixtures are intentionally synthetic and fail Mod-97.
        if iban in known:
            return
        rearranged = iban[4:] + iban[:4]
        digits = "".join(str(ord(char) - 55) if char.isalpha() else char for char in rearranged)
        remainder = 0
        for char in digits:
            remainder = (remainder * 10 + int(char)) % 97
        if remainder != 1:
            raise BankError(400, "INVALID_IBAN_CHECKSUM", "Неверная контрольная сумма IBAN")

    def balance(self, account_number: str) -> dict[str, Any]:
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT account_number,client_id,currency_code,balance FROM accounts WHERE account_number=%s",
                (account_number,),
            ).fetchone()
            if row is None:
                self._validate_iban(account_number)
                raise BankError(404, "ACCOUNT_NOT_FOUND", f"Счет {account_number} не найден")
            balance = Decimal(row["balance"])
            reserved = db.execute(
                "SELECT attributes FROM documents WHERE status IN (%s,%s)",
                (_json(STATUS_ACCEPTED), _json(STATUS_SECOND_SIGNATURE)),
            ).fetchall()
            reserved_total = Decimal("0.00")
            for document in reserved:
                attrs = json.loads(document["attributes"])
                if attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT") == account_number:
                    reserved_total += Decimal(str(attrs.get("COMMON_COLUMNS_AMOUNT") or "0"))
            available = max(Decimal("0.00"), balance - reserved_total)
            code = str(row["currency_code"])
            return {
                "accountNumber": row["account_number"],
                "clientId": int(row["client_id"]),
                "currency": {"code": code, "alphaCode": CURRENCY_ALPHA.get(code, code)},
                "balance": format_money(balance),
                "available": format_money(available),
                "reserved": format_money(reserved_total),
            }

    def list_documents(
        self,
        client_id: int,
        *,
        doc_type: str | None = None,
        status_id: int | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        is_favorite: bool | None = None,
        account_number: str | None = None,
        counterparty: str | None = None,
        direction: str | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
        text: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        self.client(client_id)
        if account_number:
            account = self.account(account_number)
            if int(account["client_id"]) != client_id:
                raise BankError(404, "ACCOUNT_NOT_FOUND", "Счет клиента не найден")
        with self.pool.connection() as db:
            rows = db.execute(
                "SELECT * FROM documents WHERE client_id=%s ORDER BY id DESC", (client_id,)
            ).fetchall()
        result = []
        for row in rows:
            doc = self._document_dict(row)
            attrs = {item["enumName"]: item.get("value") for item in doc["attributes"]}
            doc_date = self._parse_doc_date(attrs.get("COMMON_COLUMNS_DOC_DATE"))
            amount = Decimal(str(attrs.get("COMMON_COLUMNS_AMOUNT") or "0"))
            if doc_type and doc["docType"] != doc_type:
                continue
            if status_id is not None and doc["status"]["id"] != status_id:
                continue
            if date_from and (doc_date is None or doc_date < date_from):
                continue
            if date_to and (doc_date is None or doc_date > date_to):
                continue
            if is_favorite is not None and doc["isFavorite"] != is_favorite:
                continue
            if account_number and attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT") != account_number:
                continue
            if (
                counterparty
                and counterparty.casefold()
                not in str(attrs.get("COMMON_COLUMNS_CONTRAGENT", "")).casefold()
            ):
                continue
            actual_direction = str(attrs.get("COMMON_COLUMNS_DIRECTION", "OUT")).upper()
            if direction and actual_direction != direction.upper():
                continue
            if min_amount is not None and amount < min_amount:
                continue
            if max_amount is not None and amount > max_amount:
                continue
            if text:
                haystack = " ".join(
                    str(attrs.get(key) or "")
                    for key in ("PAYMENT_PURPOSE", "COMMON_COLUMNS_CONTRAGENT")
                )
                if not text_matches(text, haystack):
                    continue
            result.append(doc)
        return result[offset : offset + limit]

    def get_document(self, client_id: int, document_id: int) -> dict[str, Any]:
        self.client(client_id)
        with self.pool.connection() as db:
            row = db.execute(
                "SELECT * FROM documents WHERE id=%s AND client_id=%s",
                (document_id, client_id),
            ).fetchone()
        if row is None:
            raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
        return self._document_dict(row)

    def create_document(
        self,
        client_id: int,
        body: dict[str, Any],
        idempotency_key: str,
        request_id: str,
        post_client_creator_id: int | None = None,
        actor_user_id: str | None = None,
    ) -> tuple[int, dict[str, Any], bool]:
        self.client(client_id)
        self._validate_idempotency_key(idempotency_key)
        request_hash = hashlib.sha256(
            _json({"client_id": client_id, "body": body}).encode()
        ).hexdigest()
        with self._transaction() as db:
            cached = self._idempotent_result(db, idempotency_key, "documents.create", request_hash)
            if cached:
                return cached[0], cached[1], True
            client = self.clients[client_id]
            first_account = client.get("accounts", [None])[0] if client.get("accounts") else None
            account_row = (
                db.execute(
                    "SELECT currency_code FROM accounts WHERE account_number=%s AND client_id=%s",
                    (first_account, client_id),
                ).fetchone()
                if first_account
                else None
            )
            doc_date = self.today(db)
            attrs: dict[str, Any] = {
                "PAYMENT_TYPE": "1",
                "PAYMENT_URGENCY": "21",
                "CHARGES_TYPE": "1",
                "COMMON_COLUMNS_DOC_DATE": datetime.strptime(doc_date, "%Y-%m-%d").strftime(
                    "%d.%m.%Y"
                ),
                "COMMON_COLUMNS_DOC_NUMBER": f"DRAFT-{uuid4().hex[:8].upper()}",
                "COMMON_COLUMNS_CUSTOMER_UNP": client["unp"],
                "COMMON_COLUMNS_CUSTOMER_ACCOUNT": first_account,
                "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE": account_row["currency_code"]
                if account_row
                else "933",
            }
            if body.get("minBalance") not in (None, ""):
                min_bal = non_negative_money(body["minBalance"], code="INVALID_MIN_BALANCE")
                attrs["MIN_BALANCE"] = format_money(min_bal)
            try:
                self._validate_draft_business_rules(db, client_id, attrs)
            except BankError as exc:
                self._audit(
                    db,
                    request_id,
                    "agent",
                    "document.draft.rejected",
                    client_id,
                    None,
                    {
                        "source": "http",
                        "code": exc.code,
                        "rule_id": exc.rule_id,
                        "reason": exc.message,
                        "actorUserId": actor_user_id,
                    },
                    rule_ids=[exc.rule_id] if exc.rule_id else None,
                )
                raise
            created_row = db.execute(
                """INSERT INTO documents
                (client_id,doc_type,attributes,status,customer_creator_id,
                 post_client_creator_id,service_type,
                 is_favorite,signatures,required_signatures,version,created_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,0,'[]',1,1,%s)
                RETURNING id""",
                (
                    client_id,
                    body["docType"],
                    _json(attrs),
                    _json(STATUS_DRAFT),
                    body["customerCreatorId"],
                    post_client_creator_id,
                    body["serviceType"],
                    datetime.now(UTC).isoformat(),
                ),
            ).fetchone()
            if created_row is None:
                raise RuntimeError("PostgreSQL did not return the created document id")
            document_id = int(created_row["id"])
            response = {"id": document_id}
            self._save_idempotency(
                db, idempotency_key, "documents.create", request_hash, 201, response
            )
            self._audit(
                db,
                request_id,
                "agent",
                "document.draft.created",
                client_id,
                document_id,
                {
                    "source": "http",
                    "initiator": body,
                    "actorUserId": actor_user_id,
                    "profileUserId": actor_user_id,
                    "minBalance": attrs.get("MIN_BALANCE"),
                },
            )
        return 201, response, False

    def patch_document(
        self,
        client_id: int,
        document_id: int,
        body: dict[str, Any],
        request_id: str,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        self.client(client_id)
        items = body["attributes"]
        keys = [item["enumName"] for item in items]
        if len(set(keys)) != len(keys):
            raise BankError(400, "DUPLICATE_ATTRIBUTE", "В запросе повторяются одинаковые enumName")
        unknown = set(keys) - EDITABLE_ATTRIBUTES
        readonly = set(keys) & READ_ONLY_ATTRIBUTES
        if readonly:
            raise BankError(
                400,
                "READ_ONLY_ATTRIBUTE",
                f"Нельзя изменять системные атрибуты: {', '.join(sorted(readonly))}",
            )
        if unknown:
            raise BankError(
                400, "UNKNOWN_ATTRIBUTE", f"Неизвестные атрибуты: {', '.join(sorted(unknown))}"
            )
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM documents WHERE id=%s AND client_id=%s FOR UPDATE",
                (document_id, client_id),
            ).fetchone()
            if row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
            status_value = json.loads(row["status"])
            if status_value["id"] not in (STATUS_DRAFT["id"], STATUS_READY["id"]):
                raise BankError(
                    409,
                    "DOCUMENT_LOCKED",
                    f"Документ id={document_id} нельзя редактировать в статусе «{status_value['name']}»",
                )
            attrs = json.loads(row["attributes"])
            for item in items:
                value = item["value"]
                if value is None or value == "":
                    attrs[item["enumName"]] = None
                else:
                    attrs[item["enumName"]] = value
            try:
                self._validate_draft_business_rules(db, client_id, attrs, exclude_doc_id=document_id)
            except BankError as exc:
                self._audit(
                    db,
                    request_id,
                    "agent",
                    "document.draft.rejected",
                    client_id,
                    document_id,
                    {
                        "source": "http",
                        "code": exc.code,
                        "rule_id": exc.rule_id,
                        "reason": exc.message,
                        "actorUserId": actor_user_id,
                    },
                    rule_ids=[exc.rule_id] if exc.rule_id else None,
                )
                raise
            if body.get("isFavorite") is not None:
                is_favorite = int(body["isFavorite"])
            else:
                is_favorite = int(row["is_favorite"])
            missing = [label for key, label in REQUIRED_ATTRIBUTES.items() if not attrs.get(key)]
            current_status = STATUS_DRAFT if missing else STATUS_READY
            if missing:
                current_status = {
                    **STATUS_DRAFT,
                    "businessDescription": "Не заполнены обязательные поля: " + ", ".join(missing),
                }
            db.execute(
                """UPDATE documents SET attributes=%s,status=%s,is_favorite=%s,
                version=version+1 WHERE id=%s AND client_id=%s""",
                (_json(attrs), _json(current_status), is_favorite, document_id, client_id),
            )
            self._audit(
                db,
                request_id,
                "agent",
                "document.draft.updated",
                client_id,
                document_id,
                {
                    "source": "http",
                    "attributeNames": keys,
                    "isFavorite": bool(is_favorite),
                    "version": int(row["version"]) + 1,
                    "actorUserId": actor_user_id,
                    "profileUserId": actor_user_id,
                },
            )
            updated = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            if (
                db.execute("SELECT 1 FROM mx_payments WHERE document_id=%s", (document_id,)).fetchone()
                is not None
            ):
                self.mx.ensure_draft(
                    db,
                    updated,
                    self.clients[client_id],
                    self._counterparty_meta(client_id, attrs),
                    self.today(db),
                )
            return self._document_dict(updated)

    def issue_otp(
        self,
        client_id: int,
        document_id: int,
        signer_id: int,
        request_id: str,
        actor_user_id: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        self.client(client_id)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM documents WHERE id=%s AND client_id=%s FOR UPDATE",
                (document_id, client_id),
            ).fetchone()
            if row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
            current_status = json.loads(row["status"])
            if current_status["id"] not in (STATUS_READY["id"], STATUS_SECOND_SIGNATURE["id"]):
                raise BankError(
                    409,
                    "DOCUMENT_NOT_READY",
                    "OTP можно запросить только для готового к подписи документа",
                )
            existing_signatures = json.loads(row["signatures"])
            if any(int(item["signerId"]) == signer_id for item in existing_signatures):
                raise BankError(
                    409, "ALREADY_SIGNED_BY_USER", "Этот подписант уже подписал документ"
                )

            now = datetime.now(UTC)
            expires_at = now + timedelta(seconds=self.otp_ttl_seconds)
            db.execute(
                """UPDATE otp_challenges SET consumed_at=%s
                WHERE client_id=%s AND document_id=%s AND signer_id=%s AND consumed_at IS NULL""",
                (now.isoformat(), client_id, document_id, signer_id),
            )
            challenge_id = str(uuid4())
            code = self.otp_code if self.otp_code is not None else f"{randbelow(10_000):04d}"
            db.execute(
                """INSERT INTO otp_challenges
                (challenge_id,client_id,document_id,signer_id,document_version,
                 code_hash,issued_at,expires_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    challenge_id,
                    client_id,
                    document_id,
                    signer_id,
                    int(row["version"]),
                    hashlib.sha256(code.encode()).hexdigest(),
                    now.isoformat(),
                    expires_at.isoformat(),
                ),
            )
            self._audit(
                db,
                request_id,
                "system",
                "signature.otp.issued",
                client_id,
                document_id,
                {
                    "signerId": signer_id,
                    "documentVersion": int(row["version"]),
                    "expiresAt": expires_at.isoformat(),
                    "profileUserId": actor_user_id,
                },
            )
        return {"challengeId": challenge_id, "expiresAt": expires_at.isoformat()}, code

    def revoke_otp(self, challenge_id: str) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE otp_challenges SET consumed_at=%s WHERE challenge_id=%s AND consumed_at IS NULL",
                (datetime.now(UTC).isoformat(), challenge_id),
            )

    def sign_document(
        self,
        client_id: int,
        document_id: int,
        body: dict[str, Any],
        idempotency_key: str,
        request_id: str,
        actor_user_id: str | None = None,
    ) -> tuple[int, dict[str, Any], bool]:
        self.client(client_id)
        self._validate_idempotency_key(idempotency_key)
        self._validate_signature(body)
        request_hash = hashlib.sha256(
            _json({"client_id": client_id, "document_id": document_id, "body": body}).encode()
        ).hexdigest()
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM documents WHERE id=%s AND client_id=%s FOR UPDATE",
                (document_id, client_id),
            ).fetchone()
            cached = self._idempotent_result(db, idempotency_key, "documents.sign", request_hash)
            if cached:
                return cached[0], cached[1], True
            if row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
            current_status = json.loads(row["status"])
            if current_status["id"] not in (STATUS_READY["id"], STATUS_SECOND_SIGNATURE["id"]):
                raise BankError(
                    409,
                    "DOCUMENT_NOT_READY",
                    f"Документ находится в статусе «{current_status['name']}» и не может быть подписан",
                )
            attrs = json.loads(row["attributes"])
            missing = [label for key, label in REQUIRED_ATTRIBUTES.items() if not attrs.get(key)]
            if missing:
                raise BankError(
                    409,
                    "DOCUMENT_INCOMPLETE",
                    "Не заполнены обязательные реквизиты: " + ", ".join(missing),
                )
            amount = _money(attrs["COMMON_COLUMNS_AMOUNT"])
            account_number = attrs["COMMON_COLUMNS_CUSTOMER_ACCOUNT"]
            account = db.execute(
                "SELECT balance,currency_code FROM accounts WHERE account_number=%s AND client_id=%s FOR UPDATE",
                (account_number, client_id),
            ).fetchone()
            if account is None:
                raise BankError(
                    422, "ACCOUNT_NOT_FOUND", "Счет списания не принадлежит этому клиенту"
                )
            if str(account["currency_code"]) != str(attrs["COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE"]):
                raise BankError(
                    422, "CURRENCY_MISMATCH", "Валюта документа не совпадает с валютой счета"
                )
            balance = Decimal(account["balance"])
            reserved = Decimal("0.00")
            accepted_rows = db.execute(
                "SELECT attributes FROM documents WHERE status IN (%s,%s) AND id<>%s",
                (_json(STATUS_ACCEPTED), _json(STATUS_SECOND_SIGNATURE), document_id),
            ).fetchall()
            for accepted in accepted_rows:
                accepted_attrs = json.loads(accepted["attributes"])
                if accepted_attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT") == account_number:
                    reserved += Decimal(str(accepted_attrs.get("COMMON_COLUMNS_AMOUNT") or "0"))
            available = balance - reserved
            if available < amount:
                raise BankError(
                    422,
                    "INSUFFICIENT_FUNDS",
                    f"Недостаточно доступных средств: доступно {format_money(available)} {CURRENCY_ALPHA.get(account['currency_code'], 'BYN')}, требуется {format_money(amount)}",
                    rule_id="POL-003",
                    severity="BLOCK",
                    details={
                        "available_amount": format_money(available),
                        "requested_amount": format_money(amount),
                        "deficit_amount": format_money(amount - available),
                    },
                )
            min_balance_raw = attrs.get("MIN_BALANCE")
            if min_balance_raw not in (None, ""):
                min_balance = non_negative_money(
                    str(min_balance_raw), code="INVALID_MIN_BALANCE"
                )
                if available - amount < min_balance:
                    ccy_alpha = CURRENCY_ALPHA.get(account["currency_code"], "BYN")
                    remaining_after = available - amount
                    shortfall = min_balance - remaining_after
                    raise BankError(
                        422,
                        "MIN_BALANCE_VIOLATED",
                        (
                            f"Нарушен минимальный остаток {format_money(min_balance)} {ccy_alpha}: "
                            f"после списания {format_money(amount)} {ccy_alpha} останется "
                            f"{format_money(remaining_after)} {ccy_alpha} (не хватает {format_money(shortfall)} {ccy_alpha})"
                        ),
                        rule_id="POL-003",
                        severity="BLOCK",
                        details={
                            "available_amount": format_money(available),
                            "requested_amount": format_money(amount),
                            "min_balance": format_money(min_balance),
                            "deficit_amount": format_money(shortfall),
                        },
                    )
            signatures = json.loads(row["signatures"])
            signer = int(body["signerId"])
            if any(int(item["signerId"]) == signer for item in signatures):
                raise BankError(
                    409, "ALREADY_SIGNED_BY_USER", "Этот подписант уже подписал документ"
                )
            otp_challenge_id = None
            if body["signType"] == "OTP_SMS":
                challenge = db.execute(
                    """SELECT * FROM otp_challenges
                    WHERE client_id=%s AND document_id=%s AND signer_id=%s AND consumed_at IS NULL
                    ORDER BY issued_at DESC LIMIT 1""",
                    (client_id, document_id, signer),
                ).fetchone()
                if challenge is None:
                    raise BankError(
                        422,
                        "OTP_NOT_ISSUED",
                        "Для этого подписанта и версии документа не выпущен OTP",
                    )
                if int(challenge["document_version"]) != int(row["version"]):
                    raise BankError(
                        422,
                        "OTP_STALE",
                        "Документ изменился после выпуска OTP; запросите новый код",
                    )
                expires_at = datetime.fromisoformat(challenge["expires_at"])
                if expires_at <= datetime.now(UTC):
                    raise BankError(422, "OTP_EXPIRED", "Срок действия OTP истек")
                submitted_hash = hashlib.sha256(body["signature"].encode()).hexdigest()
                if not compare_digest(submitted_hash, challenge["code_hash"]):
                    raise BankError(422, "INVALID_OTP", "Неверный одноразовый код")
                otp_challenge_id = challenge["challenge_id"]
            signed_at = datetime.now(UTC).isoformat()
            signature_fingerprint = hashlib.sha256(body["signature"].encode()).hexdigest()
            signatures.append(
                {
                    "signerId": signer,
                    "postClientSignerId": body.get("postClientSignerId"),
                    "signType": body["signType"],
                    "signatureFingerprint": signature_fingerprint,
                    "signedAt": signed_at,
                    "documentVersion": int(row["version"]),
                }
            )
            needed = int(row["required_signatures"])
            if len(signatures) < needed:
                new_status = STATUS_SECOND_SIGNATURE
            else:
                new_status = STATUS_ACCEPTED
                attrs["COMMON_COLUMNS_DATE_RECEIVED"] = self._bank_datetime(db)
            db.execute(
                "UPDATE documents SET attributes=%s,status=%s,signatures=%s,signed_at=%s WHERE id=%s",
                (_json(attrs), _json(new_status), _json(signatures), signed_at, document_id),
            )
            if otp_challenge_id is not None:
                db.execute(
                    "UPDATE otp_challenges SET consumed_at=%s WHERE challenge_id=%s",
                    (signed_at, otp_challenge_id),
                )
            self._audit(
                db,
                request_id,
                "human",
                "document.signed",
                client_id,
                document_id,
                {
                    "signerId": signer,
                    "signType": body["signType"],
                    "statusId": new_status["id"],
                    "documentVersion": int(row["version"]),
                    "profileUserId": actor_user_id,
                },
            )
            updated = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            awaiting_second = new_status["id"] == STATUS_SECOND_SIGNATURE["id"]
            available_after = format_money(
                max(
                    Decimal("0.00"),
                    balance - reserved - (Decimal("0.00") if awaiting_second else amount),
                )
            )
            self.mx.on_document_signed(
                db,
                updated,
                self.clients[client_id],
                self._counterparty_meta(client_id, attrs),
                self.today(db),
                signer,
                signed_at,
                available_after,
                awaiting_second_signature=awaiting_second,
            )
            response = self._document_dict(updated)
            self._save_idempotency(
                db, idempotency_key, "documents.sign", request_hash, 200, response
            )
        return 200, response, False

    def set_document_status(
        self,
        document_id: int,
        status_id: int,
        request_id: str,
        business_description: str | None = None,
        execution_reference: str | None = None,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            if row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
            current = json.loads(row["status"])
            if current["id"] == STATUS_EXECUTED["id"]:
                if status_id == STATUS_EXECUTED["id"]:
                    return self._document_dict(row)
                raise BankError(
                    409, "FINAL_STATUS", "Исполненный документ нельзя перевести в другой статус"
                )
            attrs = json.loads(row["attributes"])
            if status_id == STATUS_EXECUTED["id"]:
                if current["id"] != STATUS_ACCEPTED["id"]:
                    raise BankError(
                        409,
                        "INVALID_STATUS_TRANSITION",
                        "Исполнить можно только документ, принятый банком",
                    )
                account_number = attrs["COMMON_COLUMNS_CUSTOMER_ACCOUNT"]
                amount = _money(attrs["COMMON_COLUMNS_AMOUNT"])
                account = db.execute(
                    "SELECT balance FROM accounts WHERE account_number=%s", (account_number,)
                ).fetchone()
                if account is None or Decimal(account["balance"]) < amount:
                    raise BankError(
                        409,
                        "INSUFFICIENT_FUNDS_AT_EXECUTION",
                        "На момент исполнения недостаточно средств",
                    )
                db.execute(
                    "UPDATE accounts SET balance=%s WHERE account_number=%s",
                    (format_money(Decimal(account["balance"]) - amount), account_number),
                )
                attrs["COMMON_COLUMNS_DATE_EXECUTION"] = self._bank_datetime(db)
                attrs["COMMON_COLUMNS_DOC_REFERENCE"] = (
                    execution_reference or f"MOCK{document_id:012d}"
                )
                db.execute(
                    """INSERT INTO transactions
                    (id,document_id,client_id,account_number,direction,amount,currency_code,counterparty,purpose,transaction_date)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        str(uuid4()),
                        document_id,
                        int(row["client_id"]),
                        account_number,
                        str(attrs.get("COMMON_COLUMNS_DIRECTION", "OUT")),
                        format_money(amount),
                        str(attrs["COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE"]),
                        attrs.get("COMMON_COLUMNS_CONTRAGENT"),
                        attrs.get("PAYMENT_PURPOSE"),
                        self.today(db),
                    ),
                )
                new_status = dict(STATUS_EXECUTED)
            elif status_id == STATUS_REJECTED["id"]:
                if current["id"] != STATUS_ACCEPTED["id"]:
                    raise BankError(
                        409,
                        "INVALID_STATUS_TRANSITION",
                        "Отклонить можно только документ, принятый банком",
                    )
                new_status = {
                    **STATUS_REJECTED,
                    "businessDescription": business_description or "Платеж отклонен банком",
                }
            else:
                raise BankError(400, "INVALID_STATUS", "Недопустимый статус")
            db.execute(
                "UPDATE documents SET attributes=%s,status=%s WHERE id=%s",
                (_json(attrs), _json(new_status), document_id),
            )
            self._audit(
                db,
                request_id,
                "system",
                "document.status.changed",
                int(row["client_id"]),
                document_id,
                {
                    "from": current["id"],
                    "to": status_id,
                    "profileUserId": actor_user_id,
                },
            )
            updated = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            doc_client_id = int(row["client_id"])
            cp_meta = self._counterparty_meta(doc_client_id, attrs)
            if status_id == STATUS_EXECUTED["id"]:
                balance_after = self._account_available(db, attrs["COMMON_COLUMNS_CUSTOMER_ACCOUNT"])
                self.mx.on_document_executed(
                    db,
                    updated,
                    self.clients[doc_client_id],
                    cp_meta,
                    self.today(db),
                    balance_after,
                )
            elif status_id == STATUS_REJECTED["id"]:
                balance_after = self._account_available(
                    db, attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT")
                )
                self.mx.on_document_rejected(
                    db,
                    updated,
                    self.clients[doc_client_id],
                    cp_meta,
                    self.today(db),
                    balance_after,
                )
            return self._document_dict(updated)

    def set_signature_policy(
        self,
        document_id: int,
        required_signatures: int,
        request_id: str,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            if row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
            current = json.loads(row["status"])
            if current["id"] not in (STATUS_DRAFT["id"], STATUS_READY["id"]):
                raise BankError(
                    409,
                    "DOCUMENT_LOCKED",
                    "Политику подписания нельзя менять после начала подписания",
                )
            if json.loads(row["signatures"]):
                raise BankError(
                    409, "DOCUMENT_ALREADY_SIGNED", "Для подписанного документа политика неизменна"
                )
            db.execute(
                "UPDATE documents SET required_signatures=%s WHERE id=%s",
                (required_signatures, document_id),
            )
            self._audit(
                db,
                request_id,
                "system",
                "document.signature_policy.changed",
                int(row["client_id"]),
                document_id,
                {
                    "requiredSignatures": required_signatures,
                    "profileUserId": actor_user_id,
                },
            )
            updated = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            return self._document_dict(updated)

    def transactions(
        self,
        account_number: str,
        *,
        date_from: date | None = None,
        date_to: date | None = None,
        direction: str | None = None,
        counterparty: str | None = None,
        min_amount: Decimal | None = None,
        max_amount: Decimal | None = None,
        text: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        account = self.account(account_number)
        with self.pool.connection() as db:
            rows = db.execute(
                "SELECT * FROM transactions WHERE account_number=%s ORDER BY transaction_date DESC,id",
                (account_number,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            amount = Decimal(item["amount"])
            tx_date = self._parse_any_date(item["transaction_date"])
            if date_from and (tx_date is None or tx_date < date_from):
                continue
            if date_to and (tx_date is None or tx_date > date_to):
                continue
            if direction and item["direction"].upper() != direction.upper():
                continue
            if (
                counterparty
                and counterparty.casefold() not in str(item["counterparty"] or "").casefold()
            ):
                continue
            if min_amount is not None and amount < min_amount:
                continue
            if max_amount is not None and amount > max_amount:
                continue
            if text and not text_matches(
                text, f"{item['counterparty'] or ''} {item['purpose'] or ''}"
            ):
                continue
            result.append(
                {
                    "id": item["id"],
                    "documentId": item["document_id"],
                    "accountNumber": account_number,
                    "clientId": int(account["client_id"]),
                    "date": item["transaction_date"],
                    "amount": format_money(amount),
                    "currency": CURRENCY_ALPHA.get(item["currency_code"], item["currency_code"]),
                    "direction": item["direction"],
                    "counterparty": item["counterparty"],
                    "purpose": item["purpose"],
                }
            )
        return result[offset : offset + limit]

    def obligations_for(self, client_id: int) -> list[dict[str, Any]]:
        self.client(client_id)
        return json.loads(_json(self.obligations.get(client_id, [])))

    def audit_events(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.pool.connection() as db:
            rows = db.execute(
                "SELECT * FROM audit_events ORDER BY id DESC LIMIT %s", (limit,)
            ).fetchall()
        return [
            {
                "id": row["id"],
                "requestId": row["request_id"],
                "runId": row["run_id"],
                "actor": row["actor"],
                "action": row["action"],
                "clientId": row["client_id"],
                "documentId": row["document_id"],
                "ruleIds": json.loads(row["rule_ids"] or "[]"),
                "timestamp": row["timestamp"],
                "details": mask_pii(json.loads(row["details"])),
            }
            for row in rows
        ]

    def _validate_document_attributes(self, client_id: int, attrs: dict[str, Any], db: Connection[Any] | None = None) -> None:
        account_number = attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT")
        if account_number:
            if db is not None:
                account = db.execute(
                    "SELECT client_id,currency_code FROM accounts WHERE account_number=%s",
                    (account_number,),
                ).fetchone()
            else:
                with self.pool.connection() as conn:
                    account = conn.execute(
                        "SELECT client_id,currency_code FROM accounts WHERE account_number=%s",
                        (account_number,),
                    ).fetchone()
            if account is None or int(account["client_id"]) != client_id:
                raise BankError(
                    422, "INVALID_DEBIT_ACCOUNT", "Счет списания не найден у этого клиента"
                )
            code = attrs.get("COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE")
            if code and str(code) != str(account["currency_code"]):
                raise BankError(
                    422, "CURRENCY_MISMATCH", "Валюта документа не совпадает с валютой счета"
                )
            attrs.setdefault("COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE", str(account["currency_code"]))
        amount = attrs.get("COMMON_COLUMNS_AMOUNT")
        if amount not in (None, ""):
            attrs["COMMON_COLUMNS_AMOUNT"] = format_money(_money(amount))
        doc_date = attrs.get("COMMON_COLUMNS_DOC_DATE")
        if doc_date:
            try:
                datetime.strptime(str(doc_date), "%d.%m.%Y")
            except ValueError as exc:
                raise BankError(
                    422, "INVALID_DOCUMENT_DATE", "Дата документа должна иметь формат DD.MM.YYYY"
                ) from exc
        if attrs.get("PAYMENT_PURPOSE") and len(str(attrs["PAYMENT_PURPOSE"])) > 210:
            raise BankError(
                422, "PURPOSE_TOO_LONG", "Назначение платежа не должно превышать 210 символов"
            )
        counterparty_account = attrs.get("COMMON_COLUMNS_CONTRAGENT_ACCOUNT")
        if counterparty_account:
            self._validate_iban(str(counterparty_account))
        if attrs.get("COMMON_COLUMNS_CONTRAGENT_BANK_BIC"):
            bic = str(attrs["COMMON_COLUMNS_CONTRAGENT_BANK_BIC"])
            if not (len(bic) in (8, 11) and bic.isalnum()):
                raise BankError(
                    422, "INVALID_BIC", "БИК должен содержать 8 или 11 буквенно-цифровых символов"
                )
        customer = self.clients[client_id]
        if attrs.get("COMMON_COLUMNS_CUSTOMER_UNP") not in (None, customer["unp"]):
            raise BankError(
                422, "CUSTOMER_UNP_MISMATCH", "УНП плательщика не совпадает с профилем клиента"
            )
        if attrs.get("MIN_BALANCE") not in (None, ""):
            attrs["MIN_BALANCE"] = format_money(
                non_negative_money(attrs["MIN_BALANCE"], code="INVALID_MIN_BALANCE")
            )

    def _validate_draft_business_rules(
        self,
        db: Connection[Any],
        client_id: int,
        attrs: dict[str, Any],
        *,
        exclude_doc_id: int | None = None,
    ) -> None:
        self._validate_document_attributes(client_id, attrs, db)
        doc_date = self._parse_doc_date(attrs.get("COMMON_COLUMNS_DOC_DATE"))
        if doc_date is not None and doc_date < date.fromisoformat(self.today(db)):
            raise BankError(
                422,
                "PAST_EXECUTION_DATE",
                "Дата документа не может быть раньше текущей операционной даты банка",
            )
        amount_raw = attrs.get("COMMON_COLUMNS_AMOUNT")
        if amount_raw not in (None, ""):
            amount = Decimal(str(amount_raw))
            max_amount = Decimal(os.getenv("BANK_MAX_PAYMENT_AMOUNT", "10000000.00"))
            if amount > max_amount:
                raise BankError(
                    422,
                    "AMOUNT_LIMIT_EXCEEDED",
                    f"Сумма платежа превышает допустимый лимит {format_money(max_amount)}",
                )
            account_number = str(attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT") or "")
            if account_number:
                available = Decimal(self._account_available(db, account_number))
                min_balance = Decimal(str(attrs.get("MIN_BALANCE") or "0"))
                remaining = available - amount
                if remaining < min_balance:
                    deficit = (min_balance - remaining).quantize(Decimal("0.01"))
                    raise BankError(
                        422,
                        "INSUFFICIENT_FUNDS",
                        f"Недостаточно доступных средств: доступно {format_money(available)}, "
                        f"требуется {format_money(amount)}, дефицит {format_money(deficit)}",
                        rule_id="POL-003",
                        severity="BLOCK",
                        details={
                            "available_amount": format_money(available),
                            "requested_amount": format_money(amount),
                            "deficit_amount": format_money(deficit),
                            "min_balance": format_money(min_balance),
                        },
                    )
        account_num = attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT")
        cp_acct = attrs.get("COMMON_COLUMNS_CONTRAGENT_ACCOUNT")
        purpose = str(attrs.get("PAYMENT_PURPOSE") or "").strip()
        doc_date_str = str(attrs.get("COMMON_COLUMNS_DOC_DATE") or "")
        if amount_raw not in (None, "") and account_num and cp_acct and purpose and doc_date_str:
            active_statuses = {
                _json(STATUS_DRAFT),
                _json(STATUS_READY),
                _json(STATUS_SECOND_SIGNATURE),
            }
            rows = db.execute(
                "SELECT id, attributes, status FROM documents WHERE client_id = %s",
                (client_id,),
            ).fetchall()
            for row in rows:
                if exclude_doc_id is not None and int(row["id"]) == exclude_doc_id:
                    continue
                if row["status"] not in active_statuses:
                    continue
                other = json.loads(row["attributes"])
                if (
                    other.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT") == account_num
                    and other.get("COMMON_COLUMNS_CONTRAGENT_ACCOUNT") == cp_acct
                    and other.get("COMMON_COLUMNS_AMOUNT") == attrs.get("COMMON_COLUMNS_AMOUNT")
                    and str(other.get("PAYMENT_PURPOSE") or "").strip() == purpose
                    and str(other.get("COMMON_COLUMNS_DOC_DATE") or "") == doc_date_str
                ):
                    raise BankError(
                        409,
                        "DUPLICATE_DRAFT",
                        "Активный черновик с такими же реквизитами уже существует",
                    )

    def _validate_signature(self, body: dict[str, Any]) -> None:
        if body["signType"] == "OTP_SMS":
            if not re.fullmatch(r"(?:[0-9]{4}|[0-9]{6})", body["signature"]) or (
                self.otp_code is not None and body["signature"] != self.otp_code
            ):
                raise BankError(422, "INVALID_OTP", "Неверный или истекший одноразовый код")
        elif body["signType"] == "GOS_ECP":
            import base64
            import binascii

            if not body.get("certificateSerial"):
                raise BankError(
                    400, "CERTIFICATE_REQUIRED", "Для GOS_ECP обязателен certificateSerial"
                )
            try:
                base64.b64decode(body["signature"], validate=True)
            except (binascii.Error, ValueError) as exc:
                raise BankError(
                    400, "INVALID_SIGNATURE_FORMAT", "Подпись должна быть корректной строкой Base64"
                ) from exc

    def _document_dict(self, row: dict[str, Any]) -> dict[str, Any]:
        attrs = json.loads(row["attributes"])
        response = {
            "id": int(row["id"]),
            "docType": row["doc_type"],
            "attributes": [{"enumName": key, "value": attrs[key]} for key in sorted(attrs)],
            "status": json.loads(row["status"]),
            "customerCreatorId": int(row["customer_creator_id"]),
            "postClientCreatorId": row["post_client_creator_id"],
            "serviceType": row["service_type"],
            "isFavorite": bool(row["is_favorite"]),
        }
        if row.get("signed_at") and json.loads(row["signatures"]):
            signed_at = datetime.fromisoformat(row["signed_at"]).astimezone(UTC)
            response["signed_at"] = utc_text(signed_at)
        return response

    def _parse_doc_date(self, value: Any) -> date | None:
        if not value:
            return None
        try:
            return datetime.strptime(str(value), "%d.%m.%Y").date()
        except ValueError:
            return self._parse_any_date(str(value))

    def _parse_any_date(self, value: str) -> date | None:
        for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%Y %H:%M:%S"):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        except ValueError:
            return None

    def _bank_datetime(self, db: Connection[Any]) -> str:
        return self._now(db).strftime("%d.%m.%Y %H:%M:%S")

    def _validate_idempotency_key(self, value: str) -> None:
        if not value or len(value) > 128:
            raise BankError(
                400, "IDEMPOTENCY_KEY_REQUIRED", "Требуется корректный X-Idempotency-Key"
            )
        try:
            UUID(value)
        except ValueError as exc:
            raise BankError(
                400, "INVALID_IDEMPOTENCY_KEY", "X-Idempotency-Key должен быть UUID"
            ) from exc

    def _idempotent_result(
        self,
        db: Connection[Any],
        key: str,
        operation: str,
        request_hash: str,
    ) -> tuple[int, dict[str, Any]] | None:
        row = db.execute("SELECT * FROM idempotency WHERE key=%s", (key,)).fetchone()
        if row is None:
            return None
        if row["operation"] != operation or row["request_hash"] != request_hash:
            raise BankError(
                409,
                "IDEMPOTENCY_CONFLICT",
                "X-Idempotency-Key уже использован с другими параметрами",
            )
        return int(row["status_code"]), json.loads(row["response"])

    def _save_idempotency(
        self,
        db: Connection[Any],
        key: str,
        operation: str,
        request_hash: str,
        status_code: int,
        response: dict[str, Any],
    ) -> None:
        db.execute(
            "INSERT INTO idempotency(key,operation,request_hash,status_code,response) VALUES(%s,%s,%s,%s,%s)",
            (key, operation, request_hash, status_code, _json(response)),
        )

    def _audit(
        self,
        db: Connection[Any],
        request_id: str,
        actor: str,
        action: str,
        client_id: int | None,
        document_id: int | None,
        details: dict[str, Any],
        *,
        run_id: str | None = None,
        rule_ids: list[str] | None = None,
    ) -> None:
        db.execute(
            """INSERT INTO audit_events(request_id,run_id,actor,action,client_id,document_id,rule_ids,timestamp,details)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                request_id,
                run_id,
                actor,
                action,
                client_id,
                document_id,
                _json(list(rule_ids or [])),
                datetime.now(UTC).isoformat(),
                _json(details),
            ),
        )

    def _counterparty_meta(self, client_id: int, attrs: dict[str, Any]) -> dict[str, Any] | None:
        account = attrs.get("COMMON_COLUMNS_CONTRAGENT_ACCOUNT")
        name = attrs.get("COMMON_COLUMNS_CONTRAGENT")
        for cp_id in self.client_counterparty_ids.get(client_id, []):
            cp = self.counterparties.get(cp_id)
            if cp is None:
                continue
            if account and cp.get("account") == account and (not name or cp.get("name") == name):
                return cp
        for cp_id in self.client_counterparty_ids.get(client_id, []):
            cp = self.counterparties.get(cp_id)
            if cp and name and cp.get("name") == name:
                return cp
        return None

    def _account_available(self, db: Connection[Any], account_number: str | None) -> str:
        if not account_number:
            return "0.00"
        row = db.execute(
            "SELECT balance FROM accounts WHERE account_number=%s", (account_number,)
        ).fetchone()
        if row is None:
            return "0.00"
        balance = Decimal(row["balance"])
        reserved = Decimal("0.00")
        accepted_rows = db.execute(
            "SELECT attributes FROM documents WHERE status IN (%s,%s)",
            (_json(STATUS_ACCEPTED), _json(STATUS_SECOND_SIGNATURE)),
        ).fetchall()
        for document in accepted_rows:
            doc_attrs = json.loads(document["attributes"])
            if doc_attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT") == account_number:
                reserved += Decimal(str(doc_attrs.get("COMMON_COLUMNS_AMOUNT") or "0"))
        return format_money(max(Decimal("0.00"), balance - reserved))

    def get_mx_payment(self, client_id: int, document_id: int) -> dict[str, Any]:
        self.client(client_id)
        with self.pool.connection() as db:
            return self.mx.get_summary(db, client_id, document_id)

    def get_mx_xml(self, client_id: int, document_id: int, version: str) -> bytes:
        self.client(client_id)
        with self.pool.connection() as db:
            return self.mx.get_xml(db, client_id, document_id, version)

    def get_mx_events(
        self, client_id: int, document_id: int, after: int = 0
    ) -> list[dict[str, Any]]:
        self.client(client_id)
        with self.pool.connection() as db:
            return self.mx.get_events(db, client_id, document_id, after)

    def advance_mx_payment(
        self,
        document_id: int,
        request_id: str,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            if row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
            client_id = int(row["client_id"])
            attrs = json.loads(row["attributes"])
            account_number = attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT")
            current_avail = self._account_available(db, account_number)

            def on_credit(conn: Connection[Any], doc_id: int) -> str:
                doc = conn.execute("SELECT * FROM documents WHERE id=%s", (doc_id,)).fetchone()
                doc_attrs = json.loads(doc["attributes"])
                acct_num = doc_attrs["COMMON_COLUMNS_CUSTOMER_ACCOUNT"]
                amount = _money(doc_attrs["COMMON_COLUMNS_AMOUNT"])
                acct = conn.execute(
                    "SELECT balance FROM accounts WHERE account_number=%s", (acct_num,)
                ).fetchone()
                if acct is None or Decimal(acct["balance"]) < amount:
                    raise BankError(
                        409,
                        "INSUFFICIENT_FUNDS_AT_EXECUTION",
                        "На момент исполнения недостаточно средств",
                    )
                new_bal = format_money(Decimal(acct["balance"]) - amount)
                conn.execute(
                    "UPDATE accounts SET balance=%s WHERE account_number=%s",
                    (new_bal, acct_num),
                )
                doc_attrs["COMMON_COLUMNS_DATE_EXECUTION"] = self._bank_datetime(conn)
                doc_attrs["COMMON_COLUMNS_DOC_REFERENCE"] = f"MX{doc_id:012d}"
                conn.execute(
                    """INSERT INTO transactions
                    (id,document_id,client_id,account_number,direction,amount,currency_code,counterparty,purpose,transaction_date)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        str(uuid4()),
                        doc_id,
                        int(doc["client_id"]),
                        acct_num,
                        str(doc_attrs.get("COMMON_COLUMNS_DIRECTION", "OUT")),
                        format_money(amount),
                        str(doc_attrs["COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE"]),
                        doc_attrs.get("COMMON_COLUMNS_CONTRAGENT"),
                        doc_attrs.get("PAYMENT_PURPOSE"),
                        self.today(conn),
                    ),
                )
                conn.execute(
                    "UPDATE documents SET attributes=%s,status=%s WHERE id=%s",
                    (_json(doc_attrs), _json(STATUS_EXECUTED), doc_id),
                )
                return self._account_available(conn, acct_num)

            def on_reject_or_return(conn: Connection[Any], doc_id: int, reason_code: str) -> str:
                doc = conn.execute("SELECT * FROM documents WHERE id=%s", (doc_id,)).fetchone()
                doc_attrs = json.loads(doc["attributes"])
                acct_num = doc_attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT")
                rejected = {
                    **STATUS_REJECTED,
                    "businessDescription": reason_code,
                }
                conn.execute(
                    "UPDATE documents SET status=%s WHERE id=%s",
                    (_json(rejected), doc_id),
                )
                return self._account_available(conn, acct_num)

            summary = self.mx.advance_one_stage(
                db,
                row,
                self.clients[client_id],
                self._counterparty_meta(client_id, attrs),
                self.today(db),
                current_avail,
                on_credit,
                on_reject_or_return,
            )
            self._audit(
                db,
                request_id,
                "system",
                "document.mx.advanced",
                client_id,
                document_id,
                {"mxStatus": summary["status"], "profileUserId": actor_user_id},
            )
            return summary

    def review_mx_payment(
        self,
        document_id: int,
        actor_id: int,
        approved: bool,
        evidence_type: str,
        reference: str,
        request_id: str,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            if row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
            client_id = int(row["client_id"])
            attrs = json.loads(row["attributes"])
            account_number = attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT")
            avail = self._account_available(db, account_number)

            def on_approved(conn: Connection[Any], doc_id: int) -> None:
                conn.execute(
                    "UPDATE documents SET status=%s WHERE id=%s",
                    (_json(STATUS_ACCEPTED), doc_id),
                )

            def on_rejected(conn: Connection[Any], doc_id: int, message: str) -> None:
                conn.execute(
                    "UPDATE documents SET status=%s WHERE id=%s",
                    (_json({**STATUS_REJECTED, "businessDescription": message}), doc_id),
                )

            summary = self.mx.review_held(
                db,
                row,
                self.clients[client_id],
                self._counterparty_meta(client_id, attrs),
                self.today(db),
                actor_id,
                approved,
                evidence_type,
                reference,
                avail,
                on_approved,
                on_rejected,
            )
            self._audit(
                db,
                request_id,
                "human",
                "document.mx.reviewed",
                client_id,
                document_id,
                {
                    "approved": approved,
                    "evidenceType": evidence_type,
                    "reference": reference,
                    "profileUserId": actor_user_id,
                },
            )
            return summary

    def cancel_draft(
        self,
        client_id: int,
        document_id: int,
        expected_version: int,
        request_id: str,
        actor_user_id: str | None = None,
    ) -> dict[str, Any]:
        self.client(client_id)
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM documents WHERE id=%s AND client_id=%s FOR UPDATE",
                (document_id, client_id),
            ).fetchone()
            if row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ id={document_id} не найден")
            if int(row["version"]) != expected_version:
                raise BankError(
                    409, "DOCUMENT_VERSION_CONFLICT", "Версия документа устарела"
                )
            current = json.loads(row["status"])
            if current["id"] not in (STATUS_DRAFT["id"], STATUS_READY["id"]):
                raise BankError(
                    409,
                    "DOCUMENT_LOCKED",
                    f"Документ id={document_id} нельзя отменить в статусе «{current['name']}»",
                )
            cancelled_status = {
                **STATUS_CANCELLED,
                "businessDescription": "Черновик отменен пользователем",
            }
            db.execute(
                "UPDATE documents SET status=%s, version=version+1 WHERE id=%s",
                (_json(cancelled_status), document_id),
            )
            db.execute(
                "UPDATE otp_challenges SET consumed_at=%s WHERE client_id=%s AND document_id=%s AND consumed_at IS NULL",
                (datetime.now(UTC).isoformat(), client_id, document_id),
            )
            updated = db.execute("SELECT * FROM documents WHERE id=%s", (document_id,)).fetchone()
            attrs = json.loads(updated["attributes"])
            avail = self._account_available(db, attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT"))
            self.mx.on_document_cancelled(
                db,
                updated,
                self.clients[client_id],
                self._counterparty_meta(client_id, attrs),
                self.today(db),
                avail,
            )
            self._audit(
                db,
                request_id,
                "human",
                "document.draft.cancelled",
                client_id,
                document_id,
                {"profileUserId": actor_user_id, "draftVersion": expected_version},
            )
            return self._document_dict(updated)

    def next_outbox_events(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.pool.connection() as db:
            rows = db.execute(
                """SELECT id, event_id, run_id, topic, envelope
                   FROM bank_outbox WHERE published_at IS NULL ORDER BY id LIMIT %s""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def acknowledge_outbox_event(self, event_id: str) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE bank_outbox SET published_at=%s WHERE event_id=%s AND published_at IS NULL",
                (datetime.now(UTC).isoformat(), event_id),
            )

    def list_outbox(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.pool.connection() as db:
            rows = db.execute(
                """SELECT id, event_id, run_id, topic, envelope, created_at, published_at
                   FROM bank_outbox ORDER BY id DESC LIMIT %s""",
                (limit,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "eventId": row["event_id"],
                "runId": row["run_id"],
                "topic": row["topic"],
                "createdAt": row["created_at"],
                "publishedAt": row["published_at"],
                "envelope": json.loads(row["envelope"]),
            }
            for row in rows
        ]

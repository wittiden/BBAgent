from __future__ import annotations

import json
import os
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

from psycopg import Connection

from app.errors import BankError
from app.mx.domain import REASONS, STAGES, Status, utc_text
from app.mx.engine import CURRENCY_ALPHA
from app.store import (
    STATUS_ACCEPTED,
    STATUS_CANCELLED,
    STATUS_DRAFT,
    STATUS_EXECUTED,
    STATUS_READY,
    STATUS_REJECTED,
    STATUS_SECOND_SIGNATURE,
    BankStore,
    _json,
    _money,
    format_money,
    non_negative_money,
    text_matches,
)

ALPHA_TO_NUMERIC_CCY = {alpha: code for code, alpha in CURRENCY_ALPHA.items()}


def _iso_date(value: str | None, fallback: str) -> str:
    if not value:
        return fallback
    try:
        return _strict_iso_date(value, fallback)
    except BankError:
        return fallback


def _strict_iso_date(value: Any, fallback: str, *, field_name: str = "date") -> str:
    if value is None or str(value).strip() == "":
        return fallback
    raw = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%Y %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
    except ValueError as exc:
        raise BankError(
            422,
            f"INVALID_{field_name.upper()}",
            f"Некорректный формат даты для {field_name}: {raw}",
        ) from exc


def _doc_date_str(iso_day: str) -> str:
    return date.fromisoformat(iso_day).strftime("%d.%m.%Y")


def _load_owner_map() -> dict[str, int]:
    raw = os.getenv("BANK_OWNER_CLIENT_MAP", "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return {str(k): int(v) for k, v in parsed.items()}
    except (AttributeError, json.JSONDecodeError, TypeError, ValueError):
        return {}


class KafkaCommandProcessor:
    """Executes Kafka `bank.commands` atomically against `BankStore` and emits `BankResult` to outbox."""

    def __init__(self, store: BankStore) -> None:
        self.store = store

    def resolve_owner_client_id(self, owner_id: str | None) -> int:
        if not owner_id or not str(owner_id).strip():
            raise BankError(400, "OWNER_ID_REQUIRED", "Отсутствует owner_id")
        owner_str = str(owner_id).strip()
        if owner_str.isdigit():
            cid = int(owner_str)
            if cid not in self.store.clients:
                raise BankError(404, "CLIENT_NOT_FOUND", f"Клиент с id={cid} не найден")
            return cid
        owner_map = _load_owner_map()
        if owner_str in owner_map and owner_map[owner_str] in self.store.clients:
            return owner_map[owner_str]
        parts = owner_str.split(":", 2)
        if len(parts) == 3 and parts[0] == "client" and parts[1].isascii() and parts[1].isdecimal() and parts[2]:
            client_id = int(parts[1])
            if client_id in self.store.clients:
                return client_id
        raise BankError(403, "BANK_CLIENT_FORBIDDEN", "Владелец не привязан к банковскому клиенту")

    def process_envelope(self, envelope: dict[str, Any]) -> dict[str, Any]:
        cmd_type = str(envelope.get("type") or "")
        run_id = str(envelope.get("run_id") or uuid4().hex)
        trace_id = str(envelope.get("trace_id") or run_id)
        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            payload = {}
        command_id = str(payload.get("command_id") or envelope.get("event_id") or uuid4().hex)

        with self.store._transaction() as db:
            existing = db.execute(
                "SELECT response_envelope FROM kafka_processed_commands WHERE command_id = %s",
                (command_id,),
            ).fetchone()
            if existing is not None:
                return json.loads(existing["response_envelope"])

            try:
                result_payload = self._dispatch(
                    db, cmd_type, command_id, run_id, trace_id, payload
                )
            except BankError as exc:
                result_payload = self._error_payload(cmd_type, command_id, exc)

            out_envelope = self.store.mx.enqueue_outbox_event(
                db,
                run_id=run_id,
                trace_id=trace_id,
                causation_id=command_id,
                payload=result_payload,
            )
            db.execute(
                """INSERT INTO kafka_processed_commands(command_id, operation, run_id, processed_at, response_envelope)
                   VALUES (%s, %s, %s, %s, %s)""",
                (
                    command_id,
                    cmd_type or "Unknown",
                    run_id,
                    utc_text(datetime.now(UTC)),
                    _json(out_envelope),
                ),
            )
            return out_envelope

    def _error_payload(self, cmd_type: str, command_id: str, exc: BankError) -> dict[str, Any]:
        retryable = exc.status_code in (500, 502, 503, 504)
        if exc.status_code == 504:
            next_step = "Проверьте статус операции в банке; при необходимости повторите запрос с тем же command_id"
        elif retryable:
            next_step = "Сервис банка временно недоступен; повторите запрос позже с тем же command_id"
        else:
            next_step = "Проверьте параметры запроса и повторите попытку"
        common = {
            "command_id": command_id,
            "error_code": exc.code,
            "status_code": exc.status_code,
            "retryable": retryable,
            "next_step": next_step,
        }
        if cmd_type in ("CreateDraft", "EditDraft", "CancelDraft"):
            return {
                **common,
                "operation": cmd_type,
                "status": "REJECTED",
                "rejection_reasons": [{"rule_id": exc.code, "reason": exc.message}],
            }
        if cmd_type == "FindCounterparty":
            return {
                **common,
                "operation": "FindCounterparty",
                "status": "ERROR",
                "candidates": [],
                "reason": exc.message,
            }
        if cmd_type == "Transactions":
            return {
                **common,
                "operation": "Transactions",
                "status": "ERROR",
                "transactions": [],
                "reason": exc.message,
            }
        if cmd_type == "Forecast":
            return {
                **common,
                "operation": "Forecast",
                "status": "ERROR",
                "account_id": "unknown",
                "currency": "BYN",
                "data_gaps": [exc.message],
                "reason": exc.message,
            }
        if cmd_type == "PaymentStatus":
            return {
                **common,
                "operation": "PaymentStatus",
                "status": "REJECTED",
                "payment_id": "unknown",
                "draft_version": 1,
                "state_version": 1,
                "display_status": "Отклонён",
                "reason": exc.message,
                "reason_code": exc.code,
            }
        return {
            **common,
            "operation": cmd_type or "Balance",
            "status": "ERROR",
            "reason": exc.message,
        }

    def _dispatch(
        self,
        db: Connection[Any],
        cmd_type: str,
        command_id: str,
        run_id: str,
        trace_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        owner_id = str(payload.get("owner_id") or "")
        client_id = self.resolve_owner_client_id(owner_id)
        filters = payload.get("filters")
        if filters is not None and not isinstance(filters, dict):
            raise BankError(422, "INVALID_FILTERS", "Поле filters должно быть объектом")
        filters = filters or {}
        arguments = payload.get("arguments")
        if arguments is not None and not isinstance(arguments, dict):
            raise BankError(422, "INVALID_ARGUMENTS", "Поле arguments должно быть объектом")
        arguments = arguments or {}

        fault_map = {
            "Balance": "balance.get",
            "FindCounterparty": "counterparties.list",
            "Transactions": "documents.get" if filters.get("payment_id") else "transactions.list",
            "Forecast": "forecast.get",
            "CreateDraft": "documents.create",
            "EditDraft": "documents.patch",
            "CancelDraft": "documents.cancel",
            "PaymentStatus": "documents.get",
        }
        if cmd_type in fault_map:
            self.store._consume_fault_in_tx(db, fault_map[cmd_type])

        if cmd_type == "Balance":
            return self._handle_balance(db, client_id, command_id, filters)
        if cmd_type == "FindCounterparty":
            return self._handle_find_counterparty(client_id, command_id, filters)
        if cmd_type == "Transactions":
            return self._handle_transactions(db, client_id, command_id, filters)
        if cmd_type == "Forecast":
            return self._handle_forecast(db, client_id, command_id, filters)
        if cmd_type == "CreateDraft":
            return self._handle_create_draft(
                db, client_id, command_id, run_id, trace_id, owner_id, arguments
            )
        if cmd_type == "EditDraft":
            return self._handle_edit_draft(db, client_id, command_id, owner_id, payload)
        if cmd_type == "CancelDraft":
            return self._handle_cancel_draft(db, client_id, command_id, owner_id, payload)
        if cmd_type == "PaymentStatus":
            return self._handle_payment_status(db, client_id, command_id, payload)
        raise BankError(400, "UNSUPPORTED_COMMAND", f"Неизвестная команда банка: {cmd_type}")

    def _client_accounts_summary(
        self, db: Connection[Any], client_id: int, currency_filter: str | None = None
    ) -> list[dict[str, Any]]:
        rows = db.execute(
            "SELECT account_number, currency_code, balance FROM accounts WHERE client_id = %s ORDER BY account_number",
            (client_id,),
        ).fetchall()
        preferred_accounts = self.store.preferred_debit_accounts(client_id)
        items: list[dict[str, Any]] = []
        for row in rows:
            ccy_code = str(row["currency_code"])
            alpha = CURRENCY_ALPHA.get(ccy_code, "BYN")
            if currency_filter and alpha != currency_filter.upper():
                continue
            bal = Decimal(row["balance"])
            avail = Decimal(self.store._account_available(db, row["account_number"]))
            res = max(Decimal("0.00"), bal - avail)
            items.append(
                {
                    "account_id": row["account_number"],
                    "iban": row["account_number"],
                    "currency": alpha,
                    "balance": format_money(bal),
                    "available": format_money(avail),
                    "reserved": format_money(res),
                    **({"preferred_for_debit": True} if row["account_number"] in preferred_accounts else {}),
                }
            )
        return items

    def _handle_balance(
        self,
        db: Connection[Any],
        client_id: int,
        command_id: str,
        filters: dict[str, Any],
    ) -> dict[str, Any]:
        account_id = filters.get("account_id")
        currency = filters.get("currency")
        if account_id:
            row = db.execute(
                "SELECT account_number, client_id, currency_code, balance FROM accounts WHERE account_number = %s",
                (account_id,),
            ).fetchone()
            if row is None or int(row["client_id"]) != client_id:
                raise BankError(404, "ACCOUNT_NOT_FOUND", f"Счет {account_id} не найден")
            alpha = CURRENCY_ALPHA.get(str(row["currency_code"]), "BYN")
            bal = Decimal(row["balance"])
            avail = Decimal(self.store._account_available(db, account_id))
            res = max(Decimal("0.00"), bal - avail)
            return {
                "command_id": command_id,
                "operation": "Balance",
                "status": "OK",
                "account_id": row["account_number"],
                "currency": alpha,
                "balance": format_money(bal),
                "available": format_money(avail),
                "reserved": format_money(res),
                "as_of": self.store.today(db),
            }

        accounts = self._client_accounts_summary(db, client_id, currency)
        if not accounts:
            raise BankError(404, "ACCOUNT_NOT_FOUND", "Подходящие счета клиента не найдены")
        return {
            "command_id": command_id,
            "operation": "Balance",
            "status": "OK",
            "accounts": accounts,
            "as_of": self.store.today(db),
        }

    def _handle_find_counterparty(
        self, client_id: int, command_id: str, filters: dict[str, Any]
    ) -> dict[str, Any]:
        query = str(filters.get("query") or "").strip()
        if not any(char.isalnum() for char in query):
            raise BankError(400, "QUERY_REQUIRED", "Не задан поисковый запрос контрагента")
        q_cf = query.casefold()
        ids = self.store.client_counterparty_ids.get(client_id, [])
        matches = []
        exact_matches = []
        for cp_id in ids:
            cp = self.store.counterparties.get(cp_id)
            if cp is None:
                continue
            unp = str(cp.get("unp", "")).casefold()
            candidate = {
                "id": cp["counterparty_id"],
                "name": cp["name"],
                "unp": cp["unp"],
                "iban": cp["account"],
                "bic": cp["bic"],
                "bank": cp["bank"],
                "is_known": True,
            }
            if q_cf in (cp["name"].casefold(), unp):
                exact_matches.append(candidate)
            elif text_matches(query, cp["name"]) or q_cf in unp:
                matches.append(candidate)
        matches = exact_matches or matches
        return {
            "command_id": command_id,
            "operation": "FindCounterparty",
            "status": "OK" if matches else "EMPTY",
            "candidates": matches,
        }

    def _match_counterparty_id(self, client_id: int, name: str | None) -> str | None:
        if not name:
            return None
        target = name.casefold()
        for cp_id in self.store.client_counterparty_ids.get(client_id, []):
            cp = self.store.counterparties.get(cp_id)
            if cp and cp["name"].casefold() == target:
                return cp["counterparty_id"]
        return None

    def _document_details(
        self, client_id: int, document: dict[str, Any], today_iso: str
    ) -> dict[str, Any]:
        attrs = json.loads(document["attributes"])
        recipient_account = attrs.get("COMMON_COLUMNS_CONTRAGENT_ACCOUNT")
        recipient_bic = attrs.get("COMMON_COLUMNS_CONTRAGENT_BANK_BIC")
        recipient_name = attrs.get("COMMON_COLUMNS_CONTRAGENT")
        parties = self.store.client_counterparties(client_id)
        matches = [
            cp["counterparty_id"]
            for cp in parties
            if recipient_account and recipient_bic and recipient_name
            and cp["account"] == recipient_account
            and cp["bic"] == recipient_bic
            and cp["name"].casefold() == recipient_name.casefold()
        ]
        if not matches and (recipient_unp := attrs.get("COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER")):
            matches = [cp["counterparty_id"] for cp in parties if cp.get("unp") == recipient_unp]
        amount = attrs.get("COMMON_COLUMNS_AMOUNT")
        return {
            "document_id": str(document["id"]),
            "account_id": attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT") or "",
            "counterparty_id": matches[0] if len(matches) == 1 else "",
            "counterparty_name": recipient_name or "",
            "amount": format_money(amount) if amount not in (None, "") else "",
            "currency": CURRENCY_ALPHA.get(str(attrs.get("COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE")), ""),
            "date": _iso_date(attrs.get("COMMON_COLUMNS_DOC_DATE"), today_iso),
            "purpose": attrs.get("PAYMENT_PURPOSE") or "",
            "status": json.loads(document["status"])["name"],
        }

    def _handle_transactions(
        self,
        db: Connection[Any],
        client_id: int,
        command_id: str,
        filters: dict[str, Any],
    ) -> dict[str, Any]:
        today_iso = self.store.today(db)
        payment_id = filters.get("payment_id")
        if payment_id:
            doc_row = self._find_document_by_payment_or_id(db, client_id, str(payment_id))
            if doc_row is None:
                raise BankError(404, "DOCUMENT_NOT_FOUND", f"Документ {payment_id} не найден")
            doc_payload = self._document_details(client_id, doc_row, today_iso)
            return {
                "command_id": command_id,
                "operation": "Transactions",
                "status": "OK",
                "document": doc_payload,
                "transactions": [],
            }

        account_id = filters.get("account_id")
        if account_id:
            acct = db.execute(
                "SELECT client_id FROM accounts WHERE account_number = %s", (account_id,)
            ).fetchone()
            if acct is None or int(acct["client_id"]) != client_id:
                raise BankError(404, "ACCOUNT_NOT_FOUND", f"Счет {account_id} не найден")
            rows = db.execute(
                "SELECT * FROM transactions WHERE client_id = %s AND account_number = %s ORDER BY transaction_date DESC, id",
                (client_id, account_id),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM transactions WHERE client_id = %s ORDER BY transaction_date DESC, id",
                (client_id,),
            ).fetchall()

        cp_filter = filters.get("counterparty_id")
        cp_name_filter: str | None = None
        if cp_filter:
            cp = self.store.counterparties.get(str(cp_filter))
            cp_name_filter = cp["name"] if cp else str(cp_filter)

        direction_raw = filters.get("direction")
        direction_filter = None
        if direction_raw == "debit":
            direction_filter = "OUT"
        elif direction_raw == "credit":
            direction_filter = "IN"

        try:
            date_from = (
                date.fromisoformat(
                    _strict_iso_date(filters["date_from"], today_iso, field_name="date_from")
                )
                if filters.get("date_from")
                else None
            )
            date_to = (
                date.fromisoformat(
                    _strict_iso_date(filters["date_to"], today_iso, field_name="date_to")
                )
                if filters.get("date_to")
                else None
            )
        except ValueError as exc:
            raise BankError(422, "INVALID_DATE_RANGE", "Некорректный диапазон дат") from exc
        if date_from and date_to and date_from > date_to:
            raise BankError(422, "INVALID_DATE_RANGE", "date_from не может быть позже date_to")
        try:
            min_amt = (
                non_negative_money(str(filters["min_amount"]), code="INVALID_AMOUNT")
                if filters.get("min_amount") not in (None, "")
                else None
            )
            max_amt = (
                non_negative_money(str(filters["max_amount"]), code="INVALID_AMOUNT")
                if filters.get("max_amount") not in (None, "")
                else None
            )
            limit = int(filters.get("limit") or 50)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise BankError(422, "INVALID_FILTERS", "Некорректные числовые фильтры выписки") from exc
        if limit < 1 or limit > 200:
            raise BankError(422, "INVALID_LIMIT", "limit должен быть от 1 до 200")
        query = str(filters.get("query") or "").strip()
        ccy_filter = str(filters.get("currency") or "").upper()

        items: list[dict[str, Any]] = []
        for row in rows:
            tx_iso = _iso_date(row["transaction_date"], today_iso)
            tx_date = date.fromisoformat(tx_iso)
            amt = Decimal(row["amount"])
            alpha = CURRENCY_ALPHA.get(str(row["currency_code"]), "BYN")
            if date_from and tx_date < date_from:
                continue
            if date_to and tx_date > date_to:
                continue
            if direction_filter and str(row["direction"]).upper() != direction_filter:
                continue
            if ccy_filter and alpha != ccy_filter:
                continue
            if cp_name_filter and cp_name_filter.casefold() not in str(row["counterparty"] or "").casefold():
                continue
            if min_amt is not None and amt < min_amt:
                continue
            if max_amt is not None and amt > max_amt:
                continue
            if query and not text_matches(
                query, f"{row['counterparty'] or ''} {row['purpose'] or ''}"
            ):
                continue
            matched_cp_id = self._match_counterparty_id(client_id, row["counterparty"])
            tx_obj: dict[str, Any] = {
                "transaction_id": row["id"],
                "document_id": str(row["document_id"]),
                "account_id": row["account_number"],
                "counterparty_name": row["counterparty"] or "",
                "date": tx_iso,
                "amount": format_money(amt),
                "currency": alpha,
                "direction": "credit" if str(row["direction"]).upper() == "IN" else "debit",
                "purpose": row["purpose"] or "",
            }
            if matched_cp_id:
                tx_obj["counterparty_id"] = matched_cp_id
            items.append(tx_obj)
            if len(items) >= limit:
                break

        return {
            "command_id": command_id,
            "operation": "Transactions",
            "status": "OK" if items else "EMPTY",
            "transactions": items,
        }

    def _handle_forecast(
        self,
        db: Connection[Any],
        client_id: int,
        command_id: str,
        filters: dict[str, Any],
    ) -> dict[str, Any]:
        currency = str(filters.get("currency") or "BYN").upper()
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise BankError(422, "INVALID_CURRENCY", "Валюта должна быть 3-буквенным кодом ISO")
        today_iso = self.store.today(db)
        today_date = date.fromisoformat(today_iso)

        if filters.get("target_date"):
            target_iso = _strict_iso_date(
                filters["target_date"], today_iso, field_name="target_date"
            )
            target_date = date.fromisoformat(target_iso)
            if target_date < today_date:
                raise BankError(
                    422,
                    "INVALID_TARGET_DATE",
                    "Целевая дата прогноза не может быть раньше текущей даты банка",
                )
            horizon_days = (target_date - today_date).days
        else:
            try:
                horizon_days = int(filters.get("horizon_days") if filters.get("horizon_days") is not None else 7)
            except (TypeError, ValueError) as exc:
                raise BankError(422, "INVALID_HORIZON", "horizon_days должен быть целым числом") from exc
            if horizon_days < 0 or horizon_days > 365:
                raise BankError(422, "INVALID_HORIZON", "horizon_days должен быть от 0 до 365")
            target_date = today_date + timedelta(days=horizon_days)

        account_id = filters.get("account_id")
        sources: list[dict[str, Any]] = []
        if account_id:
            row = db.execute(
                "SELECT account_number, client_id, currency_code, balance FROM accounts WHERE account_number = %s",
                (account_id,),
            ).fetchone()
            if row is None or int(row["client_id"]) != client_id:
                raise BankError(404, "ACCOUNT_NOT_FOUND", f"Счет {account_id} не найден")
            alpha = CURRENCY_ALPHA.get(str(row["currency_code"]), "BYN")
            if alpha != currency:
                raise BankError(422, "CURRENCY_MISMATCH", "Валюта счета не совпадает с валютой прогноза")
            starting = Decimal(self.store._account_available(db, account_id))
            target_acct_id = str(account_id)
            account_ids = [target_acct_id]
            account_scope = "single_account"
            account_scope_label = f"Счёт {target_acct_id}"
            sources.append(
                {
                    "id": target_acct_id,
                    "type": "account_balance",
                    "label": f"Доступный остаток по счёту {target_acct_id}",
                    "amount": format_money(starting),
                    "currency": currency,
                    "date": today_iso,
                }
            )
        else:
            accounts = self._client_accounts_summary(db, client_id, currency)
            if not accounts:
                raise BankError(404, "ACCOUNT_NOT_FOUND", f"Счета в валюте {currency} не найдены")
            starting = sum((Decimal(a["available"]) for a in accounts), Decimal("0.00"))
            account_ids = [a["account_id"] for a in accounts]
            if len(accounts) == 1:
                target_acct_id = accounts[0]["account_id"]
                account_scope = "single_account"
                account_scope_label = f"Счёт {target_acct_id}"
            else:
                target_acct_id = f"ALL_{currency}_ACCOUNTS"
                account_scope = "all_currency_accounts"
                account_scope_label = f"Все счета в {currency} ({len(accounts)})"
            for acct in accounts:
                sources.append(
                    {
                        "id": acct["account_id"],
                        "type": "account_balance",
                        "label": f"Доступный остаток по счёту {acct['account_id']}",
                        "amount": acct["available"],
                        "currency": currency,
                        "date": today_iso,
                    }
                )

        outflows = Decimal("0.00")
        inflows = Decimal("0.00")
        components: list[dict[str, Any]] = [
            {
                "label": f"Доступный остаток на {today_iso} ({account_scope_label})",
                "amount": format_money(starting),
                "currency": currency,
                "kind": "confirmed",
                "direction": "balance",
                "source_id": target_acct_id,
                "date": today_iso,
            }
        ]

        seen_obligations: set[str] = set()
        counted_outflow_signatures: set[tuple[str, str]] = set()
        for obl in self.store.obligations.get(client_id, []):
            if str(obl.get("currency", "BYN")).upper() != currency:
                continue
            if account_id and obl.get("accountNumber") != account_id:
                continue
            obl_id = str(obl.get("id") or f"{obl.get('name')}:{obl.get('dueDate')}:{obl.get('amount')}")
            if obl_id in seen_obligations:
                continue
            due = _iso_date(obl.get("dueDate"), target_date.isoformat())
            if due <= target_date.isoformat():
                seen_obligations.add(obl_id)
                amt = Decimal(str(obl["amount"])).quantize(Decimal("0.01"))
                outflows += amt
                obl_name = str(obl.get("name", "Обязательство"))
                counted_outflow_signatures.add((obl_name.casefold(), format_money(amt)))
                components.append(
                    {
                        "label": f"{obl_name} (срок {due})",
                        "amount": format_money(amt),
                        "currency": currency,
                        "kind": "confirmed",
                        "direction": "outflow",
                        "source_id": obl_id,
                        "date": due,
                    }
                )
                sources.append(
                    {
                        "id": obl_id,
                        "type": "obligation",
                        "label": obl_name,
                        "amount": format_money(amt),
                        "currency": currency,
                        "date": due,
                    }
                )

        # Explicit expected inflows if supplied in filters
        explicit_inflows = filters.get("expected_inflows") or []
        if isinstance(explicit_inflows, list):
            for idx, item in enumerate(explicit_inflows, start=1):
                if not isinstance(item, dict):
                    continue
                amt = non_negative_money(str(item.get("amount") or "0"), code="INVALID_AMOUNT")
                if amt <= 0:
                    continue
                item_date = _strict_iso_date(
                    item.get("date"), target_date.isoformat(), field_name="expected_inflow_date"
                )
                if item_date <= target_date.isoformat():
                    inflows += amt
                    label = str(item.get("label") or f"Ожидаемое поступление #{idx}")
                    src_id = str(item.get("id") or f"INFLOW-{idx}")
                    components.append(
                        {
                            "label": label,
                            "amount": format_money(amt),
                            "currency": currency,
                            "kind": "confirmed",
                            "direction": "inflow",
                            "source_id": src_id,
                            "date": item_date,
                        }
                    )
                    sources.append(
                        {
                            "id": src_id,
                            "type": "expected_inflow",
                            "label": label,
                            "amount": format_money(amt),
                            "currency": currency,
                            "date": item_date,
                        }
                    )

        # Recurring outflows & expected inflows from transaction history (without double counting)
        target_ccy_code = ALPHA_TO_NUMERIC_CCY.get(currency)
        placeholders = ",".join("%s" for _ in account_ids)
        tx_rows = db.execute(
            f"""SELECT id, document_id, account_number, direction, amount, currency_code,
                       counterparty, purpose, transaction_date
                FROM transactions
                WHERE client_id = %s AND account_number IN ({placeholders})
                ORDER BY transaction_date ASC, id ASC""",
            (client_id, *account_ids),
        ).fetchall()

        grouped_tx: dict[tuple[str, str, str], list[tuple[date, dict[str, Any]]]] = {}
        for tx in tx_rows:
            if target_ccy_code and str(tx["currency_code"]) != target_ccy_code:
                continue
            tx_d = date.fromisoformat(_iso_date(tx["transaction_date"], today_iso))
            amt_str = format_money(tx["amount"])
            cp_key = str(tx["counterparty"] or "").strip().casefold()
            direction = str(tx["direction"]).upper()
            grouped_tx.setdefault((direction, cp_key, amt_str), []).append((tx_d, tx))

        recurring_keywords = ("аренд", "зарплат", "коммун", "подпис", "лизинг")
        has_estimated_inflow = False
        for (direction, cp_key, amt_str), occurrences in grouped_tx.items():
            last_date, last_tx = occurrences[-1]
            if len(occurrences) >= 2:
                deltas = [
                    (occurrences[i][0] - occurrences[i - 1][0]).days
                    for i in range(1, len(occurrences))
                    if (occurrences[i][0] - occurrences[i - 1][0]).days > 0
                ]
                if not deltas:
                    continue
                avg_days = max(1, round(sum(deltas) / len(deltas)))
            else:
                purpose_cf = str(last_tx["purpose"] or "").casefold()
                if direction == "OUT" and any(kw in purpose_cf for kw in recurring_keywords):
                    avg_days = 30
                else:
                    continue

            next_due = last_date + timedelta(days=avg_days)
            if not (today_date < next_due <= target_date):
                continue

            amt = Decimal(amt_str)
            cp_name = str(last_tx["counterparty"] or "Контрагент")
            purpose = str(last_tx["purpose"] or "").strip()
            tx_id = str(last_tx["id"])

            if direction == "OUT":
                # Avoid double counting against confirmed obligations
                if (cp_key, amt_str) in counted_outflow_signatures or any(
                    sig_amt == amt_str and (cp_key in sig_name or sig_name in cp_key)
                    for sig_name, sig_amt in counted_outflow_signatures
                ):
                    continue
                counted_outflow_signatures.add((cp_key, amt_str))
                outflows += amt
                label = f"Оценочный регулярный платёж: {cp_name} ({purpose or 'по истории'}, ~{next_due.isoformat()})"
                components.append(
                    {
                        "label": label,
                        "amount": amt_str,
                        "currency": currency,
                        "kind": "estimated_recurring",
                        "direction": "outflow",
                        "source_id": tx_id,
                        "date": next_due.isoformat(),
                    }
                )
            else:
                inflows += amt
                has_estimated_inflow = True
                label = f"Ожидаемое регулярное поступление: {cp_name} (~{next_due.isoformat()})"
                components.append(
                    {
                        "label": label,
                        "amount": amt_str,
                        "currency": currency,
                        "kind": "estimated_recurring",
                        "direction": "inflow",
                        "source_id": tx_id,
                        "date": next_due.isoformat(),
                    }
                )
            sources.append(
                {
                    "id": tx_id,
                    "type": "historical_transaction",
                    "label": f"{cp_name}: {purpose or 'операция из выписки'}",
                    "amount": amt_str,
                    "currency": currency,
                    "date": last_date.isoformat(),
                }
            )

        projected = starting + inflows - outflows
        assumptions = [
            f"Область расчёта: {account_scope_label}, валюта {currency}",
            f"Горизонт прогноза: с {today_iso} по {target_date.isoformat()} ({horizon_days} дн.)",
            "Уже зарезервированные по подписанным/принятым черновикам суммы учтены в доступном остатке и повторно не вычитаются",
            "Обязательства и регулярные операции из истории дедуплицированы во избежание двойного счёта",
        ]
        data_gaps = self.store.forecast_source_gaps(client_id, account_ids)
        if inflows == Decimal("0.00") and not has_estimated_inflow:
            data_gaps.append("Подтверждённые будущие поступления не запланированы в банке")

        result: dict[str, Any] = {
            "command_id": command_id,
            "operation": "Forecast",
            "status": "OK",
            "account_id": target_acct_id,
            "account_ids": account_ids,
            "account_scope": account_scope,
            "account_scope_label": account_scope_label,
            "currency": currency,
            "balance_as_of": today_iso,
            "target_date": target_date.isoformat(),
            "horizon_days": horizon_days,
            "horizon": {
                "from_date": today_iso,
                "to_date": target_date.isoformat(),
                "days": horizon_days,
            },
            "starting_balance": format_money(starting),
            "expected_inflows": format_money(inflows),
            "expected_outflows": format_money(outflows),
            "projected_balance": format_money(projected),
            "components": components,
            "assumptions": assumptions,
            "sources": sources,
            "data_gaps": data_gaps,
        }

        if filters.get("payment_amount") not in (None, ""):
            planned = non_negative_money(str(filters["payment_amount"]), code="INVALID_AMOUNT")
            result["planned_purchase_amount"] = format_money(planned)
            if projected < planned:
                result["shortfall_amount"] = format_money(planned - projected)
                result["forecast_status"] = "SHORTFALL_FOR_PLANNED_PAYMENT"
            else:
                result["shortfall_amount"] = "0.00"
                result["forecast_status"] = "SUFFICIENT"
        if not any(
            component.get("kind") in {"historical_transaction", "estimated_recurring", "obligation"}
            for component in components
        ):
            data_gaps.append(
                "Нет истории движений и подтверждённых будущих операций: прогноз условный"
            )
            result["forecast_status"] = "INCOMPLETE"
            result["conditional"] = True
        return result

    def _resolve_counterparty(self, client_id: int, ref: str) -> dict[str, Any]:
        allowed_ids = self.store.client_counterparty_ids.get(client_id, [])
        if ref in allowed_ids and ref in self.store.counterparties:
            return self.store.counterparties[ref]
        ref_cf = ref.casefold().strip()
        for cp_id in allowed_ids:
            cp = self.store.counterparties.get(cp_id)
            if cp and cp["name"].casefold() == ref_cf:
                return cp
        raise BankError(404, "COUNTERPARTY_NOT_FOUND", f"Контрагент {ref} не найден")

    def _handle_create_draft(
        self,
        db: Connection[Any],
        client_id: int,
        command_id: str,
        run_id: str,
        trace_id: str,
        owner_id: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        account_id = str(arguments.get("account_id") or "").strip()
        cp_ref = str(arguments.get("counterparty_id") or "").strip()
        amount_raw = str(arguments.get("amount") or "").strip()
        currency = str(arguments.get("currency") or "BYN").upper()
        purpose = str(arguments.get("purpose") or "").strip()
        if not account_id or not cp_ref or not amount_raw:
            raise BankError(
                422,
                "MISSING_DRAFT_FIELDS",
                "Обязательные поля черновика: account_id, counterparty_id, amount, purpose",
            )
        if not re.fullmatch(r"[A-Z]{3}", currency):
            raise BankError(422, "INVALID_CURRENCY", "Валюта должна быть 3-буквенным кодом ISO")
        exec_date_iso = _strict_iso_date(
            arguments.get("execution_date"), self.store.today(db), field_name="execution_date"
        )
        min_balance_raw = arguments.get("min_balance")
        if min_balance_raw in (None, ""):
            min_balance_raw = arguments.get("reserve_amount")
        min_balance: Decimal | None = None
        if min_balance_raw not in (None, ""):
            min_balance = non_negative_money(str(min_balance_raw), code="INVALID_MIN_BALANCE")

        account = db.execute(
            "SELECT account_number, client_id, currency_code, balance FROM accounts WHERE account_number = %s",
            (account_id,),
        ).fetchone()
        if account is None or int(account["client_id"]) != client_id:
            raise BankError(422, "ACCOUNT_NOT_FOUND", "Счет списания не найден у клиента")

        acct_alpha = CURRENCY_ALPHA.get(str(account["currency_code"]), "BYN")
        if acct_alpha != currency:
            raise BankError(422, "CURRENCY_MISMATCH", "Валюта платежа не совпадает с валютой счета")

        amount = _money(amount_raw)
        cp = self._resolve_counterparty(client_id, cp_ref)
        if not purpose or len(purpose) > 210:
            raise BankError(422, "INVALID_PURPOSE", "Назначение платежа должно быть от 1 до 210 символов")

        source_document_id = arguments.get("source_document_id")
        if source_document_id is not None:
            source = self._find_document_by_payment_or_id(db, client_id, str(source_document_id))
            if (
                source is None
                or source["doc_type"] != "PAYDOCBY"
                or json.loads(source["status"])["id"] != STATUS_EXECUTED["id"]
            ):
                raise BankError(422, "INVALID_SOURCE_DOCUMENT", "Исходный исполненный документ не найден")
            details = self._document_details(client_id, source, self.store.today(db))
            expected = {
                "document_id": str(source_document_id),
                "account_id": account_id,
                "counterparty_id": cp["counterparty_id"],
                "amount": format_money(amount),
                "currency": currency,
                "purpose": purpose,
            }
            if any(details[field] != value for field, value in expected.items()):
                raise BankError(422, "SOURCE_DOCUMENT_MISMATCH", "Реквизиты отличаются от исходного документа")

        available = Decimal(self.store._account_available(db, account_id))
        if available < amount:
            return {
                "command_id": command_id,
                "operation": "CreateDraft",
                "status": "REJECTED",
                "account_id": account_id,
                "counterparty_id": cp["counterparty_id"],
                "requested_amount": format_money(amount),
                "available_amount": format_money(available),
                "deficit_amount": format_money(amount - available),
                "currency": currency,
                "rejection_reasons": [
                    {
                        "rule_id": "POL-003",
                        "rule_version": "v1",
                        "severity": "block",
                        "reason": "Недостаточно доступных средств на счёте",
                    }
                ],
            }
        if min_balance is not None and available - amount < min_balance:
            remaining_after = available - amount
            shortfall = min_balance - remaining_after
            return {
                "command_id": command_id,
                "operation": "CreateDraft",
                "status": "REJECTED",
                "account_id": account_id,
                "counterparty_id": cp["counterparty_id"],
                "requested_amount": format_money(amount),
                "available_amount": format_money(available),
                "min_balance": format_money(min_balance),
                "deficit_amount": format_money(shortfall),
                "currency": currency,
                "rejection_reasons": [
                    {
                        "rule_id": "POL-003",
                        "rule_version": "v1",
                        "severity": "block",
                        "reason": (
                            f"Нарушен минимальный остаток {format_money(min_balance)} {currency}: "
                            f"после списания {format_money(amount)} {currency} останется "
                            f"{format_money(remaining_after)} {currency} (не хватает {format_money(shortfall)} {currency})"
                        ),
                    }
                ],
            }

        client = self.store.clients[client_id]
        creator_id = int(os.getenv("BANK_KAFKA_CREATOR_ID", "30700047"))
        attrs = {
            "PAYMENT_TYPE": "1",
            "PAYMENT_URGENCY": "21",
            "CHARGES_TYPE": "1",
            "COMMON_COLUMNS_DOC_DATE": _doc_date_str(exec_date_iso),
            "COMMON_COLUMNS_DOC_NUMBER": f"DRAFT-{uuid4().hex[:8].upper()}",
            "COMMON_COLUMNS_CUSTOMER_UNP": client["unp"],
            "COMMON_COLUMNS_CUSTOMER_ACCOUNT": account_id,
            "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE": str(account["currency_code"]),
            "COMMON_COLUMNS_AMOUNT": format_money(amount),
            "PAYMENT_PURPOSE": purpose,
            "COMMON_COLUMNS_CONTRAGENT": cp["name"],
            "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER": cp["unp"],
            "COMMON_COLUMNS_CONTRAGENT_ACCOUNT": cp["account"],
            "CONTRAGENT_BANK_NAME": cp["bank"],
            "COMMON_COLUMNS_CONTRAGENT_BANK_BIC": cp["bic"],
            "COMMON_COLUMNS_CONTRAGENT_BANK_COUNTRY_CODE": "112",
        }
        account_check = self._recipient_account_check(db, client_id, attrs)
        if min_balance is not None:
            attrs["MIN_BALANCE"] = format_money(min_balance)
        self.store._validate_draft_business_rules(db, client_id, attrs)
        created_row = db.execute(
            """INSERT INTO documents
            (client_id,doc_type,attributes,status,customer_creator_id,
             post_client_creator_id,service_type,
             is_favorite,signatures,required_signatures,version,created_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s,0,'[]',1,1,%s)
            RETURNING id""",
            (
                client_id,
                "PAYDOCBY",
                _json(attrs),
                _json(STATUS_READY),
                creator_id,
                None,
                "INTERNET_CLIENT",
                datetime.now(UTC).isoformat(),
            ),
        ).fetchone()
        if created_row is None:
            raise RuntimeError("PostgreSQL did not return the created document id")
        doc_id = int(created_row["id"])
        doc_row = db.execute("SELECT * FROM documents WHERE id = %s", (doc_id,)).fetchone()
        mx_row = self.store.mx.ensure_draft(
            db, doc_row, client, cp, self.store.today(db), run_id=run_id, trace_id=trace_id
        )
        self.store._audit(
            db,
            command_id,
            "agent",
            "document.draft.created",
            client_id,
            doc_id,
            {
                "source": "kafka",
                "actorUserId": owner_id,
                "profileUserId": owner_id,
                "runId": run_id,
                "paymentId": mx_row["payment_id"],
                "minBalance": attrs.get("MIN_BALANCE"),
                "recipientAccountCheck": account_check,
                **({"sourceDocumentId": source_document_id} if source_document_id is not None else {}),
            },
            run_id=run_id,
            rule_ids=["POL-001", "POL-003", "POL-004"],
        )
        response: dict[str, Any] = {
            "command_id": command_id,
            "operation": "CreateDraft",
            "status": Status.DRAFT.value,
            "payment_id": mx_row["payment_id"],
            "document_id": str(doc_id),
            "draft_version": int(doc_row["version"]),
            "account_id": account_id,
            "counterparty_id": cp["counterparty_id"],
            "recipient": cp["name"],
            "recipient_account": cp["account"],
            "recipient_account_check": account_check,
            "created_at": doc_row["created_at"],
            "amount": format_money(amount),
            "currency": currency,
            "purpose": purpose,
            "execution_date": exec_date_iso,
            "policy_checks": [
                {
                    "rule_id": "POL-001",
                    "severity": "INFO",
                    "status": "PASS",
                    "reason": "Сумма в положительной десятичной форме и в пределах лимита",
                },
                {
                    "rule_id": "POL-003",
                    "severity": "INFO",
                    "status": "PASS",
                    "reason": "Доступных средств достаточно с учётом резерва",
                },
                {
                    "rule_id": "POL-004",
                    "severity": "INFO",
                    "status": "PASS",
                    "reason": "Активный дубликат платежа не найден",
                },
                *(
                    [{
                        "rule_id": "POL-005",
                        "severity": "WARN",
                        "status": account_check["status"],
                        "reason": (
                            "Счёт получателя отличается от предыдущего исполненного платежа"
                            if account_check["status"] == "CHANGED"
                            else "В истории нет исполненного платежа этому получателю"
                        ),
                    }]
                    if account_check["status"] in {"CHANGED", "NO_HISTORY"}
                    else []
                ),
            ],
        }
        if min_balance is not None:
            response["min_balance"] = format_money(min_balance)
        return response

    @staticmethod
    def _recipient_account_check(
        db: Connection[Any], client_id: int, attributes: dict[str, Any]
    ) -> dict[str, str]:
        previous = db.execute(
            """SELECT id, attributes::jsonb ->> 'COMMON_COLUMNS_CONTRAGENT_ACCOUNT' AS account
               FROM documents
               WHERE client_id = %s AND doc_type = 'PAYDOCBY'
                 AND status::jsonb ->> 'id' = %s
                 AND coalesce(attributes::jsonb ->> 'COMMON_COLUMNS_DIRECTION', 'OUT') = 'OUT'
                 AND attributes::jsonb ->> 'COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER' = %s
                 AND nullif(attributes::jsonb ->> 'COMMON_COLUMNS_CONTRAGENT_ACCOUNT', '') IS NOT NULL
               ORDER BY to_date(attributes::jsonb ->> 'COMMON_COLUMNS_DOC_DATE', 'DD.MM.YYYY') DESC NULLS LAST,
                        id DESC
               LIMIT 1""",
            (client_id, str(STATUS_EXECUTED["id"]), attributes["COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER"]),
        ).fetchone()
        if previous is None:
            return {"status": "NO_HISTORY"}
        account = attributes["COMMON_COLUMNS_CONTRAGENT_ACCOUNT"]
        return {
            "status": "UNCHANGED" if previous["account"] == account else "CHANGED",
            "previous_account": previous["account"],
            "source_document_id": str(previous["id"]),
        }

    def _find_document_by_payment_or_id(
        self, db: Connection[Any], client_id: int, payment_ref: str
    ) -> dict[str, Any] | None:
        mx = db.execute(
            "SELECT document_id FROM mx_payments WHERE client_id = %s AND payment_id = %s",
            (client_id, payment_ref),
        ).fetchone()
        if mx is not None:
            return db.execute(
                "SELECT * FROM documents WHERE id = %s AND client_id = %s",
                (int(mx["document_id"]), client_id),
            ).fetchone()
        if payment_ref.isdigit():
            return db.execute(
                "SELECT * FROM documents WHERE id = %s AND client_id = %s",
                (int(payment_ref), client_id),
            ).fetchone()
        return None

    def _handle_edit_draft(
        self,
        db: Connection[Any],
        client_id: int,
        command_id: str,
        owner_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        payment_ref = str(payload.get("payment_id") or "")
        try:
            expected_version = int(payload.get("draft_version") or 0)
        except (TypeError, ValueError) as exc:
            raise BankError(422, "INVALID_DRAFT_VERSION", "draft_version должен быть целым числом") from exc
        changes = payload.get("changes") or {}
        if not isinstance(changes, dict):
            raise BankError(422, "INVALID_CHANGES", "Поле changes должно быть объектом")
        doc_row = self._find_document_by_payment_or_id(db, client_id, payment_ref)
        if doc_row is None:
            raise BankError(404, "DOCUMENT_NOT_FOUND", f"Черновик {payment_ref} не найден")
        if int(doc_row["version"]) != expected_version:
            raise BankError(409, "DOCUMENT_VERSION_CONFLICT", "Версия черновика изменилась")
        status_val = json.loads(doc_row["status"])
        if status_val["id"] not in (STATUS_DRAFT["id"], STATUS_READY["id"]):
            raise BankError(409, "DOCUMENT_LOCKED", "Документ уже подписан и недоступен для правок")

        attrs = json.loads(doc_row["attributes"])
        if changes.get("account_id"):
            attrs["COMMON_COLUMNS_CUSTOMER_ACCOUNT"] = changes["account_id"]
        if changes.get("currency"):
            code = ALPHA_TO_NUMERIC_CCY.get(str(changes["currency"]).upper())
            if not code:
                raise BankError(422, "INVALID_CURRENCY", "Неизвестный код валюты")
            attrs["COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE"] = code
        if changes.get("counterparty_id"):
            cp = self._resolve_counterparty(client_id, str(changes["counterparty_id"]))
            attrs["COMMON_COLUMNS_CONTRAGENT"] = cp["name"]
            attrs["COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER"] = cp["unp"]
            attrs["COMMON_COLUMNS_CONTRAGENT_ACCOUNT"] = cp["account"]
            attrs["CONTRAGENT_BANK_NAME"] = cp["bank"]
            attrs["COMMON_COLUMNS_CONTRAGENT_BANK_BIC"] = cp["bic"]
        if changes.get("amount"):
            attrs["COMMON_COLUMNS_AMOUNT"] = changes["amount"]
        if changes.get("purpose"):
            attrs["PAYMENT_PURPOSE"] = changes["purpose"]
        if changes.get("execution_date"):
            exec_iso = _strict_iso_date(
                changes["execution_date"], self.store.today(db), field_name="execution_date"
            )
            attrs["COMMON_COLUMNS_DOC_DATE"] = _doc_date_str(exec_iso)
        min_bal_change = changes.get("min_balance")
        if min_bal_change in (None, ""):
            min_bal_change = changes.get("reserve_amount")
        if min_bal_change not in (None, ""):
            attrs["MIN_BALANCE"] = format_money(
                non_negative_money(str(min_bal_change), code="INVALID_MIN_BALANCE")
            )

        doc_id = int(doc_row["id"])
        account_check = self._recipient_account_check(db, client_id, attrs)
        self.store._validate_draft_business_rules(db, client_id, attrs, exclude_doc_id=doc_id)
        db.execute(
            "UPDATE documents SET attributes = %s, status = %s, version = version + 1 WHERE id = %s",
            (_json(attrs), _json(STATUS_READY), doc_id),
        )
        updated = db.execute("SELECT * FROM documents WHERE id = %s", (doc_id,)).fetchone()
        mx_row = self.store.mx.ensure_draft(
            db,
            updated,
            self.store.clients[client_id],
            self.store._counterparty_meta(client_id, attrs),
            self.store.today(db),
        )
        self.store._audit(
            db,
            command_id,
            "agent",
            "document.draft.updated",
            client_id,
            doc_id,
            {
                "source": "kafka",
                "actorUserId": owner_id,
                "profileUserId": owner_id,
                "attributeNames": sorted(changes.keys()),
                "version": int(updated["version"]),
                "paymentId": mx_row["payment_id"],
                "recipientAccountCheck": account_check,
            },
        )
        return {
            "command_id": command_id,
            "operation": "EditDraft",
            "status": Status.DRAFT.value,
            "payment_id": mx_row["payment_id"],
            "document_id": str(doc_id),
            "draft_version": int(updated["version"]),
            "account_id": attrs["COMMON_COLUMNS_CUSTOMER_ACCOUNT"],
            "recipient": attrs["COMMON_COLUMNS_CONTRAGENT"],
            "recipient_account": attrs["COMMON_COLUMNS_CONTRAGENT_ACCOUNT"],
            "recipient_account_check": account_check,
            "amount": attrs["COMMON_COLUMNS_AMOUNT"],
            "currency": CURRENCY_ALPHA[str(attrs["COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE"])],
            "purpose": attrs["PAYMENT_PURPOSE"],
            "created_at": updated["created_at"],
            **({"min_balance": attrs["MIN_BALANCE"]} if attrs.get("MIN_BALANCE") is not None else {}),
        }

    def _handle_cancel_draft(
        self,
        db: Connection[Any],
        client_id: int,
        command_id: str,
        owner_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        payment_ref = str(payload.get("payment_id") or "")
        try:
            expected_version = int(payload.get("draft_version") or 0)
        except (TypeError, ValueError) as exc:
            raise BankError(422, "INVALID_DRAFT_VERSION", "draft_version должен быть целым числом") from exc
        doc_row = self._find_document_by_payment_or_id(db, client_id, payment_ref)
        if doc_row is None:
            raise BankError(404, "DOCUMENT_NOT_FOUND", f"Черновик {payment_ref} не найден")
        if int(doc_row["version"]) != expected_version:
            raise BankError(409, "DOCUMENT_VERSION_CONFLICT", "Версия черновика изменилась")
        status_val = json.loads(doc_row["status"])
        if status_val["id"] not in (STATUS_DRAFT["id"], STATUS_READY["id"]):
            raise BankError(409, "DOCUMENT_LOCKED", "Нельзя отменить документ в текущем статусе")

        doc_id = int(doc_row["id"])
        cancelled = {**STATUS_CANCELLED, "businessDescription": "Черновик отменен пользователем"}
        db.execute(
            "UPDATE documents SET status = %s, version = version + 1 WHERE id = %s",
            (_json(cancelled), doc_id),
        )
        db.execute(
            "UPDATE otp_challenges SET consumed_at = %s WHERE client_id = %s AND document_id = %s AND consumed_at IS NULL",
            (datetime.now(UTC).isoformat(), client_id, doc_id),
        )
        updated = db.execute("SELECT * FROM documents WHERE id = %s", (doc_id,)).fetchone()
        attrs = json.loads(updated["attributes"])
        avail = self.store._account_available(db, attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT"))
        mx_row = self.store.mx.ensure_draft(
            db,
            updated,
            self.store.clients[client_id],
            self.store._counterparty_meta(client_id, attrs),
            self.store.today(db),
        )
        self.store.mx._transition(
            db,
            doc_id,
            Status.CANCELLED,
            utc_text(datetime.now(UTC)),
            avail,
            reason="CANCELLED_BY_USER",
            stage="СДБО",
            emit_outbox=False,
        )
        self.store._audit(
            db,
            command_id,
            "agent",
            "document.draft.cancelled",
            client_id,
            doc_id,
            {
                "source": "kafka",
                "actorUserId": owner_id,
                "profileUserId": owner_id,
                "paymentId": mx_row["payment_id"],
            },
        )
        return {
            "command_id": command_id,
            "operation": "CancelDraft",
            "status": Status.CANCELLED.value,
            "payment_id": mx_row["payment_id"],
            "document_id": str(doc_id),
            "draft_version": int(updated["version"]),
        }

    def _handle_payment_status(
        self,
        db: Connection[Any],
        client_id: int,
        command_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        payment_ref = str(payload.get("payment_id") or "")
        doc_row = self._find_document_by_payment_or_id(db, client_id, payment_ref)
        if doc_row is None:
            raise BankError(404, "PAYMENT_NOT_FOUND", f"Платеж {payment_ref} не найден")
        doc_id = int(doc_row["id"])
        attrs = json.loads(doc_row["attributes"])
        avail = self.store._account_available(db, attrs.get("COMMON_COLUMNS_CUSTOMER_ACCOUNT"))
        mx_row = db.execute(
            "SELECT * FROM mx_payments WHERE client_id = %s AND document_id = %s",
            (client_id, doc_id),
        ).fetchone()
        if mx_row is not None:
            summary = self.store.mx.get_summary(db, client_id, doc_id)
            return {
                "command_id": command_id,
                "operation": "PaymentStatus",
                "status": summary["status"],
                "display_status": summary["display_status"],
                "stage": summary["stage"],
                "reason_code": summary["reason_code"],
                "reason": summary["reason"],
                "next_step": summary["next_step"],
                "payment_id": summary["payment_id"],
                "document_id": doc_id,
                "draft_version": summary["draft_version"],
                "state_version": max(1, summary["state_version"]),
                "document_date": summary["document_date"],
                "signed_at": summary["signed_at"],
                "bank_accepted_at": summary["bank_accepted_at"],
                "settled_at": summary["settled_at"],
                "credited_at": summary["credited_at"],
                "returned_at": summary["returned_at"],
                "reconciliation": summary["reconciliation"],
                "amount": summary["amount"],
                "currency": summary["currency"],
                "account_balance_after": avail,
            }

        doc_status = json.loads(doc_row["status"])
        status_map = {
            STATUS_DRAFT["id"]: Status.DRAFT,
            STATUS_READY["id"]: Status.DRAFT,
            STATUS_SECOND_SIGNATURE["id"]: Status.SIGNED,
            STATUS_ACCEPTED["id"]: Status.ACCEPTED,
            STATUS_EXECUTED["id"]: Status.CREDITED,
            STATUS_REJECTED["id"]: Status.REJECTED,
            STATUS_CANCELLED["id"]: Status.CANCELLED,
        }
        mapped = status_map.get(int(doc_status["id"]), Status.DRAFT)
        stage, label, next_step = STAGES[mapped]
        ccy = CURRENCY_ALPHA.get(str(attrs.get("COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE") or "933"), "BYN")
        return {
            "command_id": command_id,
            "operation": "PaymentStatus",
            "status": mapped.value,
            "display_status": label,
            "stage": stage,
            "reason_code": None,
            "reason": REASONS.get(doc_status.get("businessDescription")),
            "next_step": next_step,
            "payment_id": payment_ref or str(doc_id),
            "document_id": doc_id,
            "draft_version": int(doc_row["version"]),
            "state_version": 1,
            "document_date": _iso_date(attrs.get("COMMON_COLUMNS_DOC_DATE"), self.store.today(db)),
            "signed_at": doc_row["signed_at"],
            "bank_accepted_at": None,
            "settled_at": None,
            "credited_at": None,
            "returned_at": None,
            "reconciliation": "PENDING",
            "amount": format_money(attrs.get("COMMON_COLUMNS_AMOUNT") or "0.00"),
            "currency": ccy,
            "account_balance_after": avail,
        }

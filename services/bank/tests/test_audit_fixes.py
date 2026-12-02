from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api import create_app
from app.errors import BankError
from app.kafka_commands import KafkaCommandProcessor
from app.profile_grpc.models import BankUser
from app.store import BankStore

CLIENT_ID = 2000000020
ACCOUNT_1 = "BY02BPSB30121962750139330010"
ACCOUNT_2 = "BY03BPSB30121692710539330020"


class _FakeProfile:
    async def resolve_user(self, access_token: str, request_id: str) -> BankUser:
        del request_id
        if access_token == "user-token":
            return BankUser(
                user_id="user-sub",
                username="director",
                bank_client_id=CLIENT_ID,
                bank_user_id=30700047,
                position_id=1100000025,
                roles=frozenset({"CLIENT_ADMIN"}),
                sign_limit="10000.00",
                signature_level="FIRST",
                can_sign=True,
                phone="+375291112233",
            )
        raise BankError(401, "INVALID_ACCESS_TOKEN", "Invalid")

    async def ready(self, timeout_seconds: float = 1.0) -> bool:
        del timeout_seconds
        return True

    async def close(self) -> None:
        return None


def _cmd(cmd_type: str, payload: dict, *, command_id: str | None = None) -> dict:
    return {
        "event_id": uuid4().hex,
        "type": cmd_type,
        "schema_version": 1,
        "run_id": "run-audit-1",
        "trace_id": "trace-audit-1",
        "causation_id": None,
        "timestamp": datetime.now(UTC).isoformat(),
        "payload": {
            "command_id": command_id or f"cmd-{uuid4().hex[:8]}",
            "owner_id": str(CLIENT_ID),
            **payload,
        },
    }


def _http_headers(**extra: str) -> dict[str, str]:
    return {
        "X-Request-ID": str(uuid4()),
        "Authorization": "Bearer user-token",
        **extra,
    }


def test_s5_min_balance_enforced_at_create_and_sign_time(bank_store: BankStore) -> None:
    store = bank_store
    try:
        proc = KafkaCommandProcessor(store)

        # 1999.00 BYN - 1500.00 BYN = 499.00 BYN < 500.00 BYN reserve -> rejected at CreateDraft
        store.apply_scenario("S5_1999")
        rejected = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "1500.00",
                        "currency": "BYN",
                        "purpose": "Оплата аренды",
                        "min_balance": "500.00",
                    }
                },
            )
        )["payload"]
        assert rejected["status"] == "REJECTED"
        assert rejected["deficit_amount"] == "1.00"
        assert rejected["rejection_reasons"][0]["rule_id"] == "POL-003"

        # 2000.00 BYN - 1500.00 BYN = 500.00 BYN >= 500.00 BYN -> draft created
        store.apply_scenario("S5_2000")
        created = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "1500.00",
                        "currency": "BYN",
                        "purpose": "Оплата аренды",
                        "min_balance": "500.00",
                    }
                },
            )
        )["payload"]
        assert created["status"] == "AWAITING_CONFIRMATION"
        assert created["min_balance"] == "500.00"
        doc_id = int(created["document_id"])

        # Balance drops to 1999.00 before signing -> /sign must reject BEFORE reserving funds
        store.apply_scenario("S5_1999")
        app = create_app(store, _FakeProfile())
        with TestClient(app) as client:
            otp = client.post(
                f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/otp",
                headers=_http_headers(),
                json={"signerId": 30700047},
            )
            assert otp.status_code == 201
            sign_res = client.post(
                f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/sign",
                headers=_http_headers(**{"X-Idempotency-Key": str(uuid4())}),
                json={
                    "signerId": 30700047,
                    "postClientSignerId": 1100000025,
                    "signType": "OTP_SMS",
                    "signature": "1234",
                },
            )
            assert sign_res.status_code == 422
            assert sign_res.json()["code"] == "MIN_BALANCE_VIOLATED"

            bal = client.get(f"/api/v1/accounts/{ACCOUNT_1}/balance", headers=_http_headers())
            assert bal.status_code == 200
            assert bal.json()["available"] == "1999.00"
            doc = client.get(f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}", headers=_http_headers())
            assert doc.json()["status"]["id"] == 17010
    finally:
        store.close()


def test_fault_injection_applies_to_kafka_reads_and_writes_without_duplicates(bank_store: BankStore) -> None:
    store = bank_store
    try:
        proc = KafkaCommandProcessor(store)
        store.apply_scenario("S4")

        # 500 on balance.get affects Kafka Balance
        store.inject_fault("balance.get", 500, 1, "DB read failure")
        err_bal = proc.process_envelope(
            _cmd("Balance", {"filters": {"account_id": ACCOUNT_1}})
        )["payload"]
        assert err_bal["status"] == "ERROR"
        assert err_bal["status_code"] == 500
        assert err_bal["retryable"] is True
        assert err_bal["next_step"]

        ok_bal = proc.process_envelope(
            _cmd("Balance", {"filters": {"account_id": ACCOUNT_1}})
        )["payload"]
        assert ok_bal["status"] == "OK"
        assert ok_bal["balance"] == "3000.00"

        # 503 and 504 on documents.create do not create drafts; retry creates exactly 1 draft
        store.inject_fault("documents.create", 504, 1, "Gateway timeout")
        docs_before = len(store.list_documents(CLIENT_ID))
        timed_out = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "250.00",
                        "currency": "BYN",
                        "purpose": "Тест повтора после таймаута",
                    }
                },
            )
        )["payload"]
        assert timed_out["status"] == "REJECTED"
        assert timed_out["status_code"] == 504
        assert timed_out["retryable"] is True
        assert "command_id" in timed_out["next_step"]
        assert len(store.list_documents(CLIENT_ID)) == docs_before

        retry_cid = f"cmd-retry-{uuid4().hex[:8]}"
        created = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "250.00",
                        "currency": "BYN",
                        "purpose": "Тест повтора после таймаута",
                    }
                },
                command_id=retry_cid,
            )
        )["payload"]
        assert created["status"] == "AWAITING_CONFIRMATION"
        assert len(store.list_documents(CLIENT_ID)) == docs_before + 1

        # Replaying same command_id returns cached result with 0 duplicate drafts
        replay = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "250.00",
                        "currency": "BYN",
                        "purpose": "Тест повтора после таймаута",
                    }
                },
                command_id=retry_cid,
            )
        )["payload"]
        assert replay == created
        assert len(store.list_documents(CLIENT_ID)) == docs_before + 1
    finally:
        store.close()


def test_russian_stemming_matches_arenda_in_kafka_and_http(bank_store: BankStore) -> None:
    store = bank_store
    try:
        proc = KafkaCommandProcessor(store)
        tx = proc.process_envelope(
            _cmd("Transactions", {"filters": {"query": "аренда"}})
        )["payload"]
        assert tx["status"] == "OK"
        assert len(tx["transactions"]) == 1
        assert tx["transactions"][0]["amount"] == "700.00"
        assert "аренды" in tx["transactions"][0]["purpose"].lower()

        http_tx = store.transactions(ACCOUNT_1, text="аренда")
        assert len(http_tx) == 1
        assert http_tx[0]["amount"] == "700.00"
    finally:
        store.close()


def test_repeat_payment_is_bound_to_the_executed_archive_document(bank_store: BankStore) -> None:
    proc = KafkaCommandProcessor(bank_store)
    original_id = "20095252"
    detail = proc.process_envelope(
        _cmd("Transactions", {"filters": {"payment_id": original_id}})
    )["payload"]["document"]
    assert detail["document_id"] == original_id
    assert detail["counterparty_id"] == "CP-002"
    assert detail["amount"] == "700.00"

    arguments = {
        key: detail[key]
        for key in ("account_id", "counterparty_id", "amount", "currency", "purpose")
    }
    arguments["source_document_id"] = original_id
    tampered = proc.process_envelope(
        _cmd("CreateDraft", {"arguments": {**arguments, "counterparty_id": "CP-DEMO-002"}})
    )["payload"]
    assert tampered["status"] == "REJECTED"
    assert tampered["error_code"] == "SOURCE_DOCUMENT_MISMATCH"
    assert "document_id" not in tampered

    draft = proc.process_envelope(_cmd("CreateDraft", {"arguments": arguments}))["payload"]
    assert draft["status"] == "AWAITING_CONFIRMATION"
    assert draft["document_id"] != original_id
    assert draft["amount"] == "700.00"
    assert draft["purpose"] == detail["purpose"]
    assert bank_store.get_document(CLIENT_ID, int(original_id))["status"]["id"] == 17041


def test_transaction_data_source_can_change_without_changing_the_consumer(
    bank_store: BankStore, bank_test_url: str, tmp_path: Path
) -> None:
    seed = json.loads(bank_store.seed_path.read_text(encoding="utf-8"))
    replacement = next(row["document"] for row in seed["documents"] if row["document"]["id"] == 20095252)
    amount = next(attr for attr in replacement["attributes"] if attr["enumName"] == "COMMON_COLUMNS_AMOUNT")
    amount["value"] = "725.00"
    fixture = tmp_path / "alternate-synthetic-seed.json"
    fixture.write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")

    original = KafkaCommandProcessor(bank_store).process_envelope(
        _cmd("Transactions", {"filters": {"payment_id": "20095252"}})
    )["payload"]["document"]
    alternate_store = BankStore(
        bank_test_url, seed_path=fixture, schema_name=f"bank_test_{uuid4().hex}", drop_schema_on_close=True
    )
    try:
        alternate = KafkaCommandProcessor(alternate_store).process_envelope(
            _cmd("Transactions", {"filters": {"payment_id": "20095252"}})
        )["payload"]["document"]
    finally:
        alternate_store.close()

    assert original["amount"] == "700.00"
    assert alternate == {**original, "amount": "725.00"}


def test_forecast_multi_account_labeling_recurring_and_inflows(bank_store: BankStore) -> None:
    store = bank_store
    try:
        proc = KafkaCommandProcessor(store)

        # Multi-account BYN forecast must NOT label sum with a single account ID
        fc_all = proc.process_envelope(
            _cmd("Forecast", {"filters": {"currency": "BYN", "target_date": "2026-12-20"}})
        )["payload"]
        assert fc_all["account_id"] == "ALL_BYN_ACCOUNTS"
        assert fc_all["account_scope"] == "all_currency_accounts"
        assert set(fc_all["account_ids"]) == {ACCOUNT_1, ACCOUNT_2}
        assert fc_all["horizon"] == {
            "from_date": "2026-11-24",
            "to_date": "2026-12-20",
            "days": 26,
        }
        assert len(fc_all["assumptions"]) >= 3
        assert any("Дата исходных остатков в архиве не указана" in gap for gap in fc_all["data_gaps"])
        assert any(s["type"] == "obligation" and s["id"] == "OBL-001" for s in fc_all["sources"])
        # Rent 700.00 on 2026-11-19 -> estimated recurring on 2026-12-19 (within 2026-12-20) + OBL-001 1500.00
        assert fc_all["expected_outflows"] == "2200.00"

        # Add a recurring inflow history (2 inflows 10 days apart -> next expected within horizon)
        with store._transaction() as db:
            db.execute(
                """INSERT INTO transactions
                (id,document_id,client_id,account_number,direction,amount,currency_code,counterparty,purpose,transaction_date)
                VALUES
                ('TX-REC-IN-1', 990001, %s, %s, 'IN', '1000.00', '933', 'ООО Покупатель', 'Регулярная оплата', '2026-11-10'),
                ('TX-REC-IN-2', 990002, %s, %s, 'IN', '1000.00', '933', 'ООО Покупатель', 'Регулярная оплата', '2026-11-20')""",
                (CLIENT_ID, ACCOUNT_1, CLIENT_ID, ACCOUNT_1),
            )
        fc_single = proc.process_envelope(
            _cmd(
                "Forecast",
                {
                    "filters": {
                        "account_id": ACCOUNT_1,
                        "currency": "BYN",
                        "target_date": "2026-12-05",
                    }
                },
            )
        )["payload"]
        assert fc_single["account_id"] == ACCOUNT_1
        assert fc_single["account_scope"] == "single_account"
        assert fc_single["expected_inflows"] == "1000.00"
        assert fc_single["expected_outflows"] == "1500.00"
    finally:
        store.close()


def test_unified_draft_validation_and_audit_fields(bank_store: BankStore) -> None:
    store = bank_store
    try:
        proc = KafkaCommandProcessor(store)
        store.apply_scenario("S4")

        # Invalid execution_date -> BankError (no raw exception)
        bad_date = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "100.00",
                        "currency": "BYN",
                        "purpose": "Оплата",
                        "execution_date": "not-a-date",
                    }
                },
            )
        )["payload"]
        assert bad_date["status"] == "REJECTED"
        assert bad_date["rejection_reasons"][0]["rule_id"] == "INVALID_EXECUTION_DATE"

        # Past execution_date -> PAST_EXECUTION_DATE
        past_date = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "100.00",
                        "currency": "BYN",
                        "purpose": "Оплата",
                        "execution_date": "2026-11-20",
                    }
                },
            )
        )["payload"]
        assert past_date["status"] == "REJECTED"
        assert past_date["rejection_reasons"][0]["rule_id"] == "PAST_EXECUTION_DATE"

        # Create valid draft via Kafka, then duplicate via Kafka -> DUPLICATE_DRAFT
        ok = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "333.00",
                        "currency": "BYN",
                        "purpose": "Уникальный платеж",
                    }
                },
            )
        )["payload"]
        assert ok["status"] == "AWAITING_CONFIRMATION"

        dup = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT_1,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "333.00",
                        "currency": "BYN",
                        "purpose": "Уникальный платеж",
                    }
                },
            )
        )["payload"]
        assert dup["status"] == "REJECTED"
        assert dup["rejection_reasons"][0]["rule_id"] == "DUPLICATE_DRAFT"

        # Unified audit fields present
        audits = store.audit_events(limit=10)
        created_audit = next(a for a in audits if a["action"] == "document.draft.created")
        assert created_audit["details"]["source"] == "kafka"
        assert created_audit["details"]["actorUserId"] == str(CLIENT_ID)
        assert created_audit["details"]["profileUserId"] == str(CLIENT_ID)
    finally:
        store.close()

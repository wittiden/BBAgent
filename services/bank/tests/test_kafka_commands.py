from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api import create_app
from app.errors import BankError
from app.kafka_commands import KafkaCommandProcessor
from app.profile_grpc.models import BankUser
from app.store import BankStore

CLIENT_ID = 2000000020
ACCOUNT = "BY02BPSB30121962750139330010"


def _cmd(
    cmd_type: str,
    payload: dict,
    *,
    run_id: str = "run-test-1",
    trace_id: str = "trace-test-1",
    command_id: str | None = None,
) -> dict:
    cid = command_id or f"cmd-{uuid4().hex[:8]}"
    return {
        "event_id": uuid4().hex,
        "type": cmd_type,
        "schema_version": 1,
        "run_id": run_id,
        "trace_id": trace_id,
        "causation_id": None,
        "timestamp": datetime.now(UTC).isoformat(),
        "payload": {"command_id": cid, "owner_id": str(CLIENT_ID), **payload},
    }



def test_kafka_balance_requires_bound_client(bank_store: BankStore, monkeypatch) -> None:
    monkeypatch.delenv("BANK_OWNER_CLIENT_MAP", raising=False)
    store = bank_store
    try:
        processor = KafkaCommandProcessor(store)
        store.apply_scenario("S4")
        filters = {"account_id": ACCOUNT}
        bound = processor.process_envelope(
            _cmd("Balance", {"owner_id": f"client:{CLIENT_ID}:director-subject", "filters": filters})
        )["payload"]
        unbound = processor.process_envelope(
            _cmd("Balance", {"owner_id": "unbound-subject", "filters": filters})
        )["payload"]
        assert bound["balance"] == "3000.00"
        assert unbound["status"] == "ERROR"
        assert "balance" not in unbound
    finally:
        store.close()


def test_kafka_commands_read_forecast_and_idempotency(bank_store: BankStore) -> None:
    store = bank_store
    try:
        proc = KafkaCommandProcessor(store)

        tx_evt = proc.process_envelope(_cmd("Transactions", {"filters": {"query": "аренды"}}))
        assert tx_evt["payload"]["status"] == "OK"
        assert len(tx_evt["payload"]["transactions"]) == 1
        assert tx_evt["payload"]["transactions"][0]["amount"] == "700.00"
        assert tx_evt["payload"]["transactions"][0]["date"] == "2026-11-19"

        store.apply_scenario("S4")

        bal_cmd = _cmd("Balance", {"filters": {"account_id": ACCOUNT}})
        bal_evt = proc.process_envelope(bal_cmd)
        assert bal_evt["type"] == "BankResult"
        assert bal_evt["run_id"] == "run-test-1"
        assert bal_evt["trace_id"] == "trace-test-1"
        assert bal_evt["causation_id"] == bal_cmd["payload"]["command_id"]
        assert bal_evt["payload"]["operation"] == "Balance"
        assert bal_evt["payload"]["balance"] == "3000.00"
        assert bal_evt["payload"]["currency"] == "BYN"

        # Duplicate command_id returns same event and does NOT double-insert outbox
        outbox_before = len(store.next_outbox_events())
        bal_replay = proc.process_envelope(bal_cmd)
        assert bal_replay == bal_evt
        assert len(store.next_outbox_events()) == outbox_before

        cp_evt = proc.process_envelope(_cmd("FindCounterparty", {"filters": {"query": "агро"}}))
        assert cp_evt["payload"]["status"] == "OK"
        assert {c["name"] for c in cp_evt["payload"]["candidates"]} == {
            "ООО Агро-Плюс",
            "ООО АгроПлюс Логистик",
        }

        fc_evt = proc.process_envelope(
            _cmd(
                "Forecast",
                {
                    "filters": {
                        "account_id": ACCOUNT,
                        "currency": "BYN",
                        "horizon_days": 10,
                        "payment_amount": "2000.00",
                    }
                },
            )
        )
        assert fc_evt["payload"]["starting_balance"] == "3000.00"
        assert fc_evt["payload"]["expected_outflows"] == "1500.00"
        assert fc_evt["payload"]["projected_balance"] == "1500.00"
        assert fc_evt["payload"]["shortfall_amount"] == "500.00"

        fc_all = proc.process_envelope(
            _cmd("Forecast", {"filters": {"currency": "BYN", "horizon_days": 10}})
        )
        assert fc_all["payload"]["starting_balance"] == "22830.00"
        assert fc_all["payload"]["projected_balance"] == "21330.00"
    finally:
        store.close()


def test_kafka_create_edit_cancel_draft_and_s7_pol003_and_http_sign_outbox(
    bank_store: BankStore,
) -> None:
    store = bank_store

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
                    sign_limit="5000.00",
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

    try:
        proc = KafkaCommandProcessor(store)

        # S7: 800 BYN available vs 1500 BYN -> POL-003 rejection
        store.apply_scenario("S7_800")
        s7_evt = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "1500.00",
                        "currency": "BYN",
                        "purpose": "Оплата по счету за услуги",
                    }
                },
            )
        )
        assert s7_evt["payload"]["status"] == "REJECTED"
        assert s7_evt["payload"]["deficit_amount"] == "700.00"
        assert s7_evt["payload"]["rejection_reasons"][0]["rule_id"] == "POL-003"

        # S4: 3000 BYN available -> CreateDraft -> EditDraft -> HTTP OTP + Sign -> BankResult ACCEPTED_BY_BANK
        store.apply_scenario("S4")
        created_evt = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "1500.00",
                        "currency": "BYN",
                        "purpose": "Оплата по договору за услуги",
                    }
                },
                run_id="run-s4-kafka",
                trace_id="trace-s4-kafka",
            )
        )
        assert created_evt["payload"]["status"] == "AWAITING_CONFIRMATION"
        payment_id = created_evt["payload"]["payment_id"]
        doc_id = int(created_evt["payload"]["document_id"])
        assert created_evt["payload"]["draft_version"] == 1
        assert created_evt["payload"]["recipient_account"] != ACCOUNT
        assert created_evt["payload"]["recipient_account_check"] == {
            "status": "CHANGED",
            "previous_account": "BY45BPSB30121962750139330099",
            "source_document_id": "20095253",
        }

        edited_evt = proc.process_envelope(
            _cmd(
                "EditDraft",
                {
                    "payment_id": payment_id,
                    "draft_version": 1,
                    "changes": {"purpose": "Оплата по договору за услуги №2"},
                },
                run_id="run-s4-kafka",
                trace_id="trace-s4-kafka",
            )
        )
        assert edited_evt["payload"]["status"] == "AWAITING_CONFIRMATION"
        assert edited_evt["payload"]["draft_version"] == 2
        assert edited_evt["payload"]["recipient_account_check"] == created_evt["payload"]["recipient_account_check"]

        # Sign via HTTP (web BFF flow)
        app = create_app(store, _FakeProfile())
        with TestClient(app) as client:
            h = {
                "X-Request-ID": "7bc0d13f-4911-4aeb-894e-83c258c628c1",
                "Authorization": "Bearer user-token",
            }
            assert (
                client.post(
                    f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/otp",
                    headers=h,
                    json={"signerId": 30700047},
                ).status_code
                == 201
            )
            signed = client.post(
                f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/sign",
                headers={**h, "X-Idempotency-Key": str(uuid4())},
                json={
                    "signerId": 30700047,
                    "postClientSignerId": 1100000025,
                    "signType": "OTP_SMS",
                    "signature": "1234",
                },
            )
            assert signed.status_code == 200
            assert signed.json()["status"]["id"] == 17020

        # Outbox must contain BankResult(ACCEPTED_BY_BANK) correlated to run-s4-kafka & trace-s4-kafka!
        outbox = store.next_outbox_events(limit=50)
        import json

        envelopes = [json.loads(item["envelope"]) for item in outbox]
        accepted = [
            e
            for e in envelopes
            if e["payload"].get("operation") == "PaymentStatus"
            and e["payload"].get("status") == "ACCEPTED_BY_BANK"
        ]
        assert len(accepted) == 1
        assert accepted[0]["run_id"] == "run-s4-kafka"
        assert accepted[0]["trace_id"] == "trace-s4-kafka"
        assert accepted[0]["payload"]["account_balance_after"] == "1500.00"

        status_evt = proc.process_envelope(
            _cmd("PaymentStatus", {"payment_id": payment_id}, run_id="run-s4-kafka")
        )
        assert status_evt["payload"]["status"] == "ACCEPTED_BY_BANK"
        assert status_evt["payload"]["state_version"] == 1

        # CancelDraft on a fresh draft
        draft2 = proc.process_envelope(
            _cmd(
                "CreateDraft",
                {
                    "arguments": {
                        "account_id": ACCOUNT,
                        "counterparty_id": "CP-DEMO-001",
                        "amount": "100.00",
                        "currency": "BYN",
                        "purpose": "Отменяемый черновик",
                    }
                },
            )
        )
        cancelled = proc.process_envelope(
            _cmd(
                "CancelDraft",
                {
                    "payment_id": draft2["payload"]["payment_id"],
                    "draft_version": 1,
                },
            )
        )
        assert cancelled["payload"]["status"] == "CANCELLED"
    finally:
        store.close()

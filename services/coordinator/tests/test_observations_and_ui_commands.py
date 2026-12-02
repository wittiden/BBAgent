from __future__ import annotations

import json
from datetime import UTC, datetime

from coordinator_app.models import OutboxEvent, RunRecord, StepRecord
from coordinator_app.observations import bank_result_to_observation
from coordinator_app.orchestrator import _append_history, _build_trace, process_incoming_event
from coordinator_app.runner import handle_kafka_batch
from coordinator_app.schemas import make_envelope, scrub_secrets


def test_trace_records_persisted_step_times_and_reads_older_history(monkeypatch) -> None:
    start = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
    finish = start.replace(second=1)
    times = iter((start, finish))
    monkeypatch.setattr("coordinator_app.orchestrator.utcnow", lambda: next(times))
    run = RunRecord(history_json=json.dumps([{"role": "user", "content": "Earlier request"}]))
    _append_history(run, {"role": "user", "content": "Покажи баланс"})
    _append_history(run, {
        "role": "step", "content": "Запрос остатка", "step_id": "step-1",
        "action": "bank_read", "arguments": {"operation": "get_balance"},
    })

    trace = _build_trace(RunRecord(history_json=run.history_json))
    assert "at" not in trace[0]
    assert trace[1]["at"] == start.isoformat()
    assert trace[2]["at"] == finish.isoformat()
    assert trace[2]["step_id"] == "step-1"
    assert trace[2]["operation"] == "bank_read:get_balance"


def test_secret_scrubbing_removes_otp_and_keys() -> None:
    dirty = {
        "id": "obs_1",
        "otp": "1234",
        "otp_code": "1234",
        "nested": {"signature": "sig", "bank_api_key": "k", "safe": "ok"},
        "items": [{"password": "p", "amount": "10.00"}],
    }
    cleaned = scrub_secrets(dirty)
    assert "otp" not in cleaned
    assert "otp_code" not in cleaned
    assert cleaned["nested"] == {"safe": "ok"}
    assert cleaned["items"] == [{"amount": "10.00"}]


def test_observations_mapping_for_forecast_and_document() -> None:
    doc_obs = bank_result_to_observation(
        {
            "command_id": "cmd-doc",
            "operation": "Transactions",
            "status": "OK",
            "document": {
                "document_id": "doc_rent_2026_11",
                "account_id": "acc_byn_01",
                "counterparty_id": "cp_arendaservice_01",
                "amount": "700.00",
                "currency": "BYN",
                "purpose": "Оплата аренды",
            },
        },
        "obs_doc_1",
    )
    assert doc_obs["kind"] == "payment_document"
    assert doc_obs["document"]["document_id"] == "doc_rent_2026_11"

    fc_obs = bank_result_to_observation(
        {
            "command_id": "cmd-fc",
            "operation": "Forecast",
            "status": "OK",
            "account_id": "acc_byn_01",
            "currency": "BYN",
            "starting_balance": "1000.00",
            "expected_outflows": "700.00",
            "projected_balance": "300.00",
            "forecast_status": "SHORTFALL_FOR_PLANNED_PAYMENT",
            "shortfall_amount": "200.00",
        },
        "obs_fc_1",
    )
    assert fc_obs["kind"] == "forecast"
    assert fc_obs["forecast"]["status"] == "SHORTFALL_FOR_PLANNED_PAYMENT"
    assert fc_obs["forecast"]["projected_balance"] == "300.00"


def test_ui_edit_draft_and_cancel_draft_and_stale_step(session_factory, settings) -> None:
    with session_factory() as session, session.begin():
        process_incoming_event(
            session,
            "ui.commands",
            make_envelope(
                event_id="e-u1",
                event_type="ChatSubmitted",
                run_id="run-ui",
                trace_id="trace-ui",
                payload={"command_id": "c-u1", "owner_id": "u1", "message": "Платеж"},
            ),
            settings,
        )
        # Stale step_id decision must be ignored
        process_incoming_event(
            session,
            "agent.events",
            make_envelope(
                event_id="e-stale",
                event_type="AgentDecision",
                run_id="run-ui",
                trace_id="trace-ui",
                payload={
                    "step_id": "run-ui-s99",
                    "action": "answer",
                    "arguments": {"text": "stale", "sources": []},
                    "evidence": [],
                },
            ),
            settings,
        )
        run = session.get(RunRecord, "run-ui")
        assert run is not None and run.state == "RUNNING"

        # Step 1 -> draft
        process_incoming_event(
            session,
            "agent.events",
            make_envelope(
                event_id="e-dec",
                event_type="AgentDecision",
                run_id="run-ui",
                trace_id="trace-ui",
                payload={
                    "step_id": "run-ui-s1",
                    "action": "draft",
                    "arguments": {
                        "account_id": "acc_1",
                        "counterparty_id": "cp_1",
                        "amount": "100.00",
                        "currency": "BYN",
                        "purpose": "Услуги",
                    },
                    "evidence": [],
                },
            ),
            settings,
        )
        process_incoming_event(
            session,
            "bank.events",
            make_envelope(
                event_id="e-dr",
                event_type="BankResult",
                run_id="run-ui",
                trace_id="trace-ui",
                payload={
                    "command_id": "cmd-run-ui-s1",
                    "operation": "CreateDraft",
                    "status": "AWAITING_CONFIRMATION",
                    "payment_id": "pay-ui-1",
                    "draft_version": 1,
                },
            ),
            settings,
        )
        assert run.state == "WAITING_CONFIRMATION"

        # EditDraft via ui.commands -> BankResult EditDraft v2
        process_incoming_event(
            session,
            "ui.commands",
            make_envelope(
                event_id="e-edit",
                event_type="EditDraft",
                run_id="run-ui",
                trace_id="trace-ui",
                payload={
                    "command_id": "cmd-edit-1",
                    "payment_id": "pay-ui-1",
                    "draft_version": 1,
                    "changes": {"purpose": "Аренда офиса"},
                },
            ),
            settings,
        )
        process_incoming_event(
            session,
            "bank.events",
            make_envelope(
                event_id="e-edit-res",
                event_type="BankResult",
                run_id="run-ui",
                trace_id="trace-ui",
                payload={
                    "command_id": "cmd-edit-1",
                    "operation": "EditDraft",
                    "status": "AWAITING_CONFIRMATION",
                    "payment_id": "pay-ui-1",
                    "draft_version": 2,
                },
            ),
            settings,
        )
        assert run.draft_version == 2
        card = json.loads(run.payment_card_json or "{}")
        assert card["purpose"] == "Аренда офиса"

        # CancelDraft via ui.commands -> BankResult CancelDraft
        process_incoming_event(
            session,
            "ui.commands",
            make_envelope(
                event_id="e-cancel",
                event_type="CancelDraft",
                run_id="run-ui",
                trace_id="trace-ui",
                payload={
                    "command_id": "cmd-cancel-1",
                    "payment_id": "pay-ui-1",
                    "draft_version": 2,
                },
            ),
            settings,
        )
        process_incoming_event(
            session,
            "bank.events",
            make_envelope(
                event_id="e-cancel-res",
                event_type="BankResult",
                run_id="run-ui",
                trace_id="trace-ui",
                payload={
                    "command_id": "cmd-cancel-1",
                    "operation": "CancelDraft",
                    "status": "CANCELLED",
                    "payment_id": "pay-ui-1",
                    "draft_version": 2,
                },
            ),
            settings,
        )
        assert run.state == "CANCELLED"
        assert session.get(StepRecord, "run-ui-s1") is not None


def test_invalid_envelope_routed_to_dlq(session_factory, settings) -> None:
    bad_evt = {"type": "ChatSubmitted", "payload": {}}
    assert handle_kafka_batch(session_factory, settings, [("ui.commands", json.dumps(bad_evt).encode())]) == 0
    with session_factory() as session:
        dlq = session.query(OutboxEvent).filter(OutboxEvent.topic == settings.dlq_topic).one()
        assert json.loads(dlq.payload_json)["type"] == "InvalidEnvelope"

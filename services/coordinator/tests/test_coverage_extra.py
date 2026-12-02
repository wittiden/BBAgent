from __future__ import annotations

import asyncio
import json

import aiokafka
import httpx
import pytest

from coordinator_app import main, observations, runner, tasks
from coordinator_app.models import OutboxEvent, RunRecord, StepRecord
from coordinator_app.schemas import AgentErrorResponse, StepRequest


def test_outbox_fetch_and_mark(session_factory) -> None:
    with session_factory() as session, session.begin():
        session.add(
            OutboxEvent(
                event_id="event-extra",
                topic="ui.events",
                partition_key="run-extra",
                payload_json="{}",
            )
        )
    pending = runner.fetch_pending_outbox(session_factory, 10)
    assert pending[0][1] == "event-extra"
    runner.mark_outbox_published(session_factory, pending[0][0])
    assert runner.fetch_pending_outbox(session_factory, 10) == []


def test_dispatch_failure_and_handle_kafka_batch_guards(session_factory, settings) -> None:
    with session_factory() as session, session.begin():
        session.add(
            RunRecord(
                run_id="run-extra",
                trace_id="trace-extra",
                owner_id="owner",
                state="RUNNING",
                version=1,
                step_count=1,
                current_step_id="run-extra-s1",
            )
        )
        session.add(
            StepRecord(
                step_id="run-extra-s1",
                run_id="run-extra",
                step_number=1,
                trace_id="trace-extra",
                status="PENDING",
                request_json=json.dumps({"schema_version": 1, "run_id": "run-extra"}),
            )
        )

    def fail(_step_id: str, _queue: str | None) -> str:
        raise RuntimeError("celery down")

    assert runner.dispatch_pending_steps(session_factory, settings, dispatcher=fail) == 0
    assert runner.handle_kafka_batch(
        session_factory,
        settings,
        [
            ("ui.commands", b"x" * 262_145),
            ("ui.commands", b"not-json"),
            ("ui.commands", b"[]"),
        ],
    ) == 0


def test_run_orchestrator_stops_and_disposes(monkeypatch, settings) -> None:
    calls: list[str] = []

    class Producer:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            calls.append("producer-start")

        async def send_and_wait(self, *args, **kwargs):
            calls.append("send")

        async def stop(self):
            calls.append("producer-stop")

    class Consumer:
        def __init__(self, *args, **kwargs):
            pass

        async def start(self):
            calls.append("consumer-start")

        async def getmany(self, **kwargs):
            raise asyncio.CancelledError

        async def commit(self):
            calls.append("commit")

        async def stop(self):
            calls.append("consumer-stop")

    class Engine:
        def dispose(self):
            calls.append("dispose")

    monkeypatch.setattr(aiokafka, "AIOKafkaProducer", Producer)
    monkeypatch.setattr(aiokafka, "AIOKafkaConsumer", Consumer)
    monkeypatch.setattr(runner, "create_session_factory", lambda _url: (Engine(), object()))
    monkeypatch.setattr(runner, "fetch_pending_outbox", lambda *_args: [])
    monkeypatch.setattr(runner, "dispatch_pending_steps", lambda *_args: 0)
    monkeypatch.setattr(runner, "recover_runs", lambda *_args: None)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.run_orchestrator(settings))
    assert "producer-start" in calls
    assert "consumer-start" in calls
    assert "consumer-stop" in calls
    assert "producer-stop" in calls
    assert "dispose" in calls


def test_main_and_task_dispatch(monkeypatch, settings) -> None:
    async def noop(_settings=None):
        return None

    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "run_orchestrator", noop)
    main.main()

    sent: list[dict] = []

    def fake_send_task(*args, **kwargs):
        sent.append(kwargs)
        return "task-id"

    monkeypatch.setattr(tasks.celery_app, "send_task", fake_send_task)
    monkeypatch.setattr(tasks, "get_settings", lambda: settings)
    assert tasks.dispatch_step_to_celery("run-extra-s1")
    assert sent[0]["queue"] == settings.celery_queue
    with pytest.raises(ValueError):
        tasks.process_step("")

    retryable = tasks._extract_error(httpx.Response(503, text="not-json"), "fallback")
    assert retryable == ("fallback", True)
    parsed = AgentErrorResponse(
        code="agent_down", message="down", trace_id="t", step_id="s", retryable=False, details=[]
    )
    assert tasks._extract_error(httpx.Response(400, json=parsed.model_dump()), "fallback") == (
        "agent_down",
        False,
    )


def test_observations_cover_remaining_mappings() -> None:
    balance = observations.bank_result_to_observation(
        {"operation": "Balance", "balance": "100.00", "currency": "BYN", "account_id": "acc"},
        "obs-balance",
    )
    assert balance["kind"] == "balance"
    assert balance["balance"].get("available", True)

    unavailable = observations.bank_result_to_observation(
        {"operation": "Balance", "status": "UNAVAILABLE", "missing_fields": ["accounts"]},
        "obs-unavailable",
    )
    assert unavailable["kind"] == "balance"
    assert unavailable["missing_fields"] == ["accounts"]

    accounts = observations.bank_result_to_observation(
        {"operation": "Balance", "accounts": [{"id": "a"}], "as_of": "2026-01-01"},
        "obs-accounts",
    )
    assert accounts["kind"] == "accounts"
    assert accounts["as_of"] == "2026-01-01"

    rejected = observations.bank_result_to_observation(
        {
            "operation": "CreateDraft",
            "status": "REJECTED",
            "rejection_reasons": [{"rule_id": "POL-003", "reason": "no funds", "severity": "BLOCK"}],
            "account_id": "acc",
            "requested_amount": "100.00",
        },
        "obs-rejected",
    )
    assert rejected["kind"] == "policy_refusal"
    assert rejected["rejection"]["rule_id"] == "POL-003"

    status = observations.bank_result_to_observation(
        {"operation": "PaymentStatus", "status": "ACCEPTED_BY_BANK", "payment_id": "p"},
        "obs-status",
    )
    assert status["kind"] == "payment_status"

    rules = observations.rules_found_to_observation(
        {"command_id": "cmd", "rules": [{"rule_id": "POL-003", "version": "v1", "excerpt": "e", "source": "s"}]},
        "obs-rules",
    )
    assert rules["rules"][0]["rule_id"] == "POL-003"
    empty = observations.rules_found_to_observation(
        {"empty_reason": "NO_CONFIRMED_SOURCE"}, "obs-empty"
    )
    assert empty["empty_reason"] == "NO_CONFIRMED_SOURCE"

    card = observations.draft_result_to_card(
        {"payment_id": "p", "amount": "0", "recipient_account_check": {"status": "CHANGED"}},
        {"counterparty_id": "cp", "account_id": "acc", "purpose": "purpose"},
    )
    assert card["amount"] == "0.01"
    assert card["recipient_account_check"]["status"] == "CHANGED"


def test_reserve_attempt_rejects_unknown_run_and_bad_agent_error(monkeypatch, session_factory, settings) -> None:
    request = StepRequest(
        schema_version=1,
        run_id="missing-run",
        step_id="missing-step",
        trace_id="trace",
        message="hi",
        history=[],
        observations=[],
        allowed_actions=["answer"],
    )
    assert tasks._reserve_attempt(session_factory, request, settings) == (0, "inactive_step", 0)

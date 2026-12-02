from __future__ import annotations

import json
import logging

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from coordinator_app.audit import emit_audit_log, mask_pii
from coordinator_app.config import Settings
from coordinator_app.db import normalize_db_url
from coordinator_app.models import AuditEvent
from coordinator_app.orchestrator import _trim_context_to_budget
from mx_projection import Projection


def test_sqlite_is_rejected_everywhere() -> None:
    with pytest.raises(ValidationError):
        Settings(db_url="sqlite:///./data/coordinator.sqlite3")
    with pytest.raises(ValueError):
        normalize_db_url("sqlite:///./data/coordinator.sqlite3")
    with pytest.raises(ValueError):
        Projection("sqlite:///./data/mx.sqlite3")

    normalized = normalize_db_url("postgresql://user:pass@localhost:5432/coord")
    assert normalized == "postgresql+psycopg://user:pass@localhost:5432/coord"


def test_prompt_budget_trims_oldest_history_deterministically() -> None:
    history = [{"role": "step", "content": f"step-{i} " + ("x" * 200)} for i in range(15)]
    observations = [{"id": f"obs_{i}", "kind": "balance", "data": "y" * 100} for i in range(4)]

    trimmed_hist, trimmed_obs = _trim_context_to_budget(
        "Проверь баланс",
        history,
        observations,
        max_chars=1200,
    )
    total_len = len(
        json.dumps(
            {"message": "Проверь баланс", "history": trimmed_hist, "observations": trimmed_obs},
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )
    assert total_len <= 1200
    assert any("пропущено" in item["content"] for item in trimmed_hist)
    assert trimmed_hist[-1]["content"].startswith("step-14 ")


def test_audit_log_masks_iban_unp_phone_and_email(caplog: pytest.LogCaptureFixture) -> None:
    dirty = {
        "iban": "BY86AKBB10100000002966000000",
        "note": "Счёт BY86AKBB10100000002966000000, УНП 190123456, тел +375 29 123-45-67, test@bank.by",
        "otp_code": "6543",
    }
    masked = mask_pii(dirty)
    assert masked["iban"] == "***"
    assert "otp_code" not in masked
    assert "BY86AKBB10100000002966000000" not in masked["note"]
    assert "190123456" not in masked["note"]
    assert "123-45-67" not in masked["note"]
    assert "test@bank.by" not in masked["note"]

    with caplog.at_level(logging.INFO, logger="bbagent.coordinator.audit"):
        entry = emit_audit_log(
            run_id="run-audit-1",
            actor="user-1",
            action="ChatSubmitted",
            rule_ids=["POL-003"],
            duration_ms=42,
            trace_id="trace-audit-1",
            details={"message": "Оплати на BY86AKBB10100000002966000000 УНП 190123456"},
        )
    assert entry["rule_ids"] == ["POL-003"]
    assert entry["duration_ms"] == 42
    assert "190123456" not in caplog.text
    assert "BY86AKBB10100000002966000000" not in caplog.text


def test_persisted_audit_survives_restart_and_rejects_mutation(session_factory):
    with session_factory.begin() as session:
        emit_audit_log(
            session=session, run_id="run-audit-1", actor="client:1:owner",
            action="ChatSubmitted", trace_id="trace-audit-1",
        )
    with session_factory() as session:
        stored = session.scalar(select(AuditEvent))
        assert stored is not None
        assert json.loads(stored.entry_json)["action"] == "ChatSubmitted"
        assert "client:1:owner" not in stored.entry_json
        session.delete(stored)
        with pytest.raises(DBAPIError, match="audit is append-only"):
            session.commit()

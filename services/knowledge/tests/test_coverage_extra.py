from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest
from pydantic import SecretStr

from knowledge import app as app_module
from knowledge import (
    backfill_embeddings,
    embeddings,
    evaluate_retrieval,
    reconcile,
    seed_data,
    wait_for_db,
)
from knowledge.config import settings
from knowledge.contracts import SearchRulesResponse
from knowledge.db import get_session


class _Response:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int) -> bytes:
        return json.dumps(self.payload).encode()


class _Opener:
    def __init__(self, payload: dict) -> None:
        self.payload = payload

    def open(self, *_args, **_kwargs) -> _Response:
        return _Response(self.payload)


def test_embeddings_cover_success_private_data_and_invalid_responses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "openrouter_api_key", SecretStr("test-key"))
    vector = [3.0, 4.0] + [0.0] * (embeddings.DIMENSIONS - 2)
    monkeypatch.setattr(
        embeddings,
        "build_opener",
        lambda *_args: _Opener(
            {
                "model": embeddings.MODEL,
                "data": [{"embedding": vector}],
                "usage": {"prompt_tokens": 7},
            }
        ),
    )

    result = embeddings.embed_text("hello")
    assert result is not None
    assert abs(sum(value * value for value in result) - 1.0) < 1e-9
    assert embeddings.embed_text("Bearer secret", query=True) is None

    monkeypatch.setattr(
        embeddings,
        "build_opener",
        lambda *_args: _Opener({"model": "other", "data": [{"embedding": vector}]}),
    )
    assert embeddings.embed_text("hello") is None

    monkeypatch.setattr(
        embeddings,
        "build_opener",
        lambda *_args: _Opener(
            {
                "model": embeddings.MODEL,
                "data": [{"embedding": [0.0] * embeddings.DIMENSIONS}],
            }
        ),
    )
    assert embeddings.embed_text("hello") is None

    class FailingOpener:
        def __init__(self, error: Exception) -> None:
            self.error = error

        def open(self, *_args, **_kwargs):
            raise self.error

    monkeypatch.setattr(
        embeddings,
        "build_opener",
        lambda *_args: FailingOpener(HTTPError("u", 503, "down", {}, None)),
    )
    assert embeddings.embed_text("hello") is None
    monkeypatch.setattr(embeddings, "build_opener", lambda *_args: FailingOpener(URLError("down")))
    assert embeddings.embed_text("hello") is None


def test_wait_for_db_success_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, _statement):
            return None

    class Engine:
        def __init__(self, error: Exception | None = None) -> None:
            self.error = error
            self.disposed = False

        def connect(self):
            if self.error:
                raise self.error
            return Conn()

        def dispose(self):
            self.disposed = True

    monkeypatch.setattr(wait_for_db, "create_engine", lambda *args, **kwargs: Engine())
    wait_for_db.wait_for_db(timeout_seconds=1, interval_seconds=0)

    failing = Engine(OSError("down"))
    monkeypatch.setattr(wait_for_db, "create_engine", lambda *args, **kwargs: failing)
    with pytest.raises(OSError):
        wait_for_db.wait_for_db(timeout_seconds=0, interval_seconds=0)
    assert failing.disposed is True


def test_get_session_generator_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    class Session:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

    session = Session()
    monkeypatch.setattr("knowledge.db.SessionLocal", lambda: session)
    dependency = get_session()
    assert next(dependency) is session
    dependency.close()
    assert session.closed is True


def test_reconcile_main_prints_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["reconcile", "--seed", "seed.json", "--output", "out.json"]
    )
    monkeypatch.setattr(
        reconcile, "reconcile_file", lambda seed, output: {"ok": True, "seed": str(seed)}
    )
    reconcile.main()
    assert json.loads(capsys.readouterr().out) == {"ok": True, "seed": "seed.json"}


def test_evaluate_retrieval_lexical_and_ready_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def search(_session, request):
        if request.query == "negative":
            return SimpleNamespace(rules=[], reason="NO_MATCH")
        return SimpleNamespace(rules=[SimpleNamespace(rule_id="POL-003")], reason=None)

    monkeypatch.setattr(evaluate_retrieval, "SessionLocal", Session)
    monkeypatch.setattr(evaluate_retrieval, "search_rules", search)
    monkeypatch.setattr(evaluate_retrieval, "embedding_enabled", lambda: False)
    cases = [{"query": "positive", "rule_id": "POL-003"}, {"query": "negative", "rule_id": None}]
    lexical = evaluate_retrieval.evaluate(cases)
    assert lexical["semantic"] == {"status": "unavailable"}
    assert lexical["hybrid"] == {"status": "unavailable"}
    assert lexical["lexical"]["top_1"] == 1.0
    assert lexical["lexical"]["correct_abstention"] == 1.0

    monkeypatch.setattr(evaluate_retrieval, "embedding_enabled", lambda: True)
    monkeypatch.setattr(evaluate_retrieval, "vector_ready", lambda _session: True)
    monkeypatch.setattr(evaluate_retrieval, "embed_text", lambda _text, query: [1.0])
    ready = evaluate_retrieval.evaluate(cases)
    assert ready["semantic"]["status"] == "measured"
    assert ready["hybrid"]["status"] == "measured"


def test_backfill_embeddings_updates_and_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    class Result:
        def __init__(self, *, rows=None, rowcount=0) -> None:
            self.rows = rows or []
            self.rowcount = rowcount

        def all(self):
            return self.rows

    class Session:
        def __init__(self, factory) -> None:
            self.factory = factory

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement):
            if self.factory.select_calls == 0:
                self.factory.select_calls += 1
                return Result(rows=[("POL-003", "v1", "hash", "text")])
            return Result(rowcount=1)

    class Factory:
        def __init__(self) -> None:
            self.select_calls = 0

        def __call__(self):
            return Session(self)

        def begin(self):
            return Session(self)

    factory = Factory()
    monkeypatch.setattr(backfill_embeddings, "SessionLocal", factory)
    monkeypatch.setattr(backfill_embeddings, "embed_text", lambda _text: [1.0])
    monkeypatch.setattr(backfill_embeddings, "vector_ready", lambda _session: True)
    assert backfill_embeddings.backfill() == {
        "model": backfill_embeddings.MODEL_ID,
        "written": 1,
        "ready": True,
    }

    factory = Factory()
    monkeypatch.setattr(backfill_embeddings, "SessionLocal", factory)
    monkeypatch.setattr(backfill_embeddings, "embed_text", lambda _text: None)
    with pytest.raises(ValueError):
        backfill_embeddings.backfill()


def test_seed_data_helpers_and_cli(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert seed_data._date(None) is None
    assert seed_data._date("bad") is None
    assert seed_data._date("01.12.2026").isoformat() == "2026-12-01"

    data_dir = Path(seed_data.__file__).resolve().parents[2] / "data"
    monkeypatch.setattr(seed_data, "embedding_enabled", lambda: False)
    with pytest.raises(ValueError):
        seed_data.load_seed(data_dir / "organizer_synthetic_seed.json", False, True)

    monkeypatch.setenv("KNOWLEDGE_RULES_ONLY", "true")
    monkeypatch.setattr(sys, "argv", ["seed_data", "--replace-source-data"])
    with pytest.raises(SystemExit):
        seed_data.main()

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Factory:
        def begin(self):
            return Session()

    monkeypatch.setattr(seed_data, "SessionLocal", Factory())
    monkeypatch.setattr(seed_data, "seed_rules", lambda _session, _with_embeddings: 5)
    monkeypatch.setattr(sys, "argv", ["seed_data"])
    seed_data.main()
    assert json.loads(capsys.readouterr().out) == {"rules_seeded": 5}

    monkeypatch.delenv("KNOWLEDGE_RULES_ONLY")
    monkeypatch.setattr(seed_data, "load_seed", lambda *args: {"ok": True})
    seed_data.main()
    assert json.loads(capsys.readouterr().out) == {"ok": True}


def test_json_formatter_and_kafka_message_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    record = logging.LogRecord("knowledge", logging.INFO, "file", 1, "message", None, None)
    record.trace_id = "trace"
    record.status_code = 200
    payload = json.loads(app_module.JsonFormatter().format(record))
    assert payload["trace_id"] == "trace"
    assert payload["status_code"] == 200

    assert app_module._non_empty_str(" value ") == "value"
    assert app_module._non_empty_str(None) is None
    invalid = app_module._build_invalid_command_envelope(
        {"run_id": "run", "trace_id": "trace", "payload": {"command_id": "cmd"}}
    )
    assert invalid.payload.empty_reason == "INVALID_SEARCH_COMMAND"

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        app_module,
        "_response",
        lambda request, session: SearchRulesResponse(rules=[], reason="NONE"),
    )
    raw = {
        "event_id": "event",
        "type": "SearchRules",
        "schema_version": 1,
        "run_id": "run",
        "trace_id": "trace",
        "causation_id": "cmd",
        "timestamp": "2026-01-01T00:00:00Z",
        "payload": {"command_id": "cmd", "query": "q", "limit": 3},
    }
    key, event = app_module.process_kafka_message(json.dumps(raw).encode(), Session())
    assert key == "run"
    assert event["payload"]["status"] == "EMPTY"


def test_consume_forever_and_lifespan_control_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    class Message:
        value = b"{}"

    class Consumer:
        def __init__(self, *args, **kwargs):
            self.sent = False
            self.stopped = False

        async def start(self):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self.sent:
                self.sent = True
                return Message()
            raise asyncio.CancelledError

        async def commit(self):
            return None

        async def stop(self):
            self.stopped = True

    class Producer:
        def __init__(self, *args, **kwargs):
            self.sent = False
            self.stopped = False

        async def start(self):
            return None

        async def send_and_wait(self, *args, **kwargs):
            self.sent = True

        async def stop(self):
            self.stopped = True

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(app_module, "AIOKafkaConsumer", Consumer)
    monkeypatch.setattr(app_module, "AIOKafkaProducer", Producer)
    monkeypatch.setattr(app_module, "process_kafka_message", lambda value, session: ("key", {}))
    monkeypatch.setattr(app_module, "SessionLocal", Session)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app_module.consume_forever())

    async def run_lifespan() -> None:
        async with app_module.lifespan(app_module.app):
            pass

    monkeypatch.setattr(settings, "app_mode", "api")
    asyncio.run(run_lifespan())

import json

import httpx

from e2e.integrated_acceptance import AcceptanceSession, check_repeat_signing


def test_repeat_signing_checks_one_correlated_acceptance_and_replay(capsys):
    run = {"run_id": "run", "trace_id": "trace", "status": "waiting_confirmation"}
    payment = {"id": "new-draft", "version": 2}
    outcome = {"bank_status": "Принят банком", "signed_at": "2026-12-02T09:00:00Z", "decision_id": "decision"}
    requests = []

    def respond(request):
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, body))
        if request.url.path.endswith("/challenge"):
            return httpx.Response(200, json={"token": "test-token"})
        if request.url.path.endswith("/confirm"):
            return httpx.Response(200, json=outcome)
        return httpx.Response(200, json=run | {
            "status": "submitting",
            "signed_at": outcome["signed_at"],
            "trace": [{"operation": "POST /sign"}],
        })

    with httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(respond)) as client:
        check_repeat_signing(AcceptanceSession(client, "test-csrf", 1), run, payment, "654321")

    assert requests == [
        ("POST", "/payments/new-draft/challenge", {"version": 2}),
        ("POST", "/payments/new-draft/confirm", {"version": 2, "token": "test-token", "code": "654321"}),
        ("POST", "/payments/new-draft/confirm", {"version": 2, "token": "test-token", "code": "654321"}),
        ("GET", "/runs/run", None),
    ]
    report = capsys.readouterr().out
    assert json.loads(report) == {"check": "S8-signed-and-replayed", "status": "submitting", "trace_id": "trace"}
    assert "654321" not in report

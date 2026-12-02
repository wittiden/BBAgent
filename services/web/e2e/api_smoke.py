"""Run from services/web with python -m e2e.api_smoke."""
import json
import os

from fastapi.testclient import TestClient

os.environ["BBAGENT_DB_URL"] = "memory://"
os.environ["BBAGENT_RATE_LIMIT_ENABLED"] = "false"
os.environ.pop("BBAGENT_KAFKA", None)

import backend.app as web_app
from backend.app import STORE, app, normalize_run_updated


def main():
    client = TestClient(app)
    assert client.get("/health").json() == {"service": "web", "status": "ok"}
    assert client.get("/health/ready").json()["status"] == "ready"
    headers = {"X-CSRF-Token": client.get("/session").json()["csrf"]}

    def chat(message, key, continuation=None):
        response = client.post("/chat", headers=headers | {"Idempotency-Key": key},
                               json={"message": message, "continuation_id": continuation})
        assert response.status_code == 202, response.text
        return run(response.json()["run_id"])

    def run(run_id):
        return client.get("/runs/" + run_id).json()

    def payment(path, body, method="POST", expected=200):
        response = client.request(method, path, headers=headers, json=body)
        assert response.status_code == expected, response.text
        return response.json()

    def balance():
        return client.get("/session").json()["balance"]

    source = chat("Найди последнюю операцию ООО Альфа", "test-search")
    assert source["sources"][-1]["id"] == "20095193"
    draft = chat("Повтори последний платёж этому поставщику", "test-repeat", source["run_id"])
    assert draft["payment"]["amount"] == "840.50", draft
    assert chat("Повтори последний платёж этому поставщику", "test-repeat", source["run_id"])["run_id"] == draft["run_id"]
    path = "/payments/" + draft["payment"]["id"]
    version = {"version": 1}
    assert balance() == "3000.00"
    other = TestClient(app)
    assert other.get("/session").status_code == 200
    assert other.get("/runs/" + draft["run_id"]).status_code == 404
    assert client.post(path + "/challenge", json=version).status_code == 403
    token = payment(path + "/challenge", version)["token"]
    payment(path + "/confirm", version | {"token": token, "code": "0000"}, expected=422)
    assert balance() == "3000.00"
    token = payment(path + "/challenge", version)["token"]
    payment(path, version | {"purpose": "Оплата новой поставки"}, "PATCH")
    payment(path + "/confirm", version | {"token": token, "code": "4201"}, expected=409)
    version = {"version": 2}
    token = payment(path + "/challenge", version)["token"]
    confirmation = version | {"token": token, "code": "4201"}
    outcome = payment(path + "/confirm", confirmation)
    assert outcome["bank_status"] == "Принят банком"
    assert payment(path + "/confirm", confirmation) == outcome
    assert run(draft["run_id"])["trace"][-1]["operation"] == "POST /sign"
    assert balance() == "2159.50"
    cancelled = chat("Повтори последний платёж ООО Ромашка", "test-cancel")
    payment("/payments/" + cancelled["payment"]["id"] + "/cancel", {"version": 1})
    assert run(cancelled["run_id"])["status"] == "cancelled"
    assert balance() == "2159.50"
    for query, key, status in (
        ("500", "case-500", "failed"),
        ("Найди операцию у неизвестного", "case-empty", "clarify"),
        ("Переведи денег", "case-missing", "clarify"),
        ("Заплати ООО Ромашка -10", "case-negative", "clarify"),
        ("Заплати Агро 300", "case-ambiguous", "clarify"),
    ):
        result = chat(query, key)
        assert result["status"] == status, result
        reason = chat("Почему ты так решил?", key + "-why", result["run_id"])
        assert reason["trace"] == result["trace"]
    assert chat("Хватит ли денег к пятнице?", "test-forecast")["forecast"]["expected"] == "1459.50"
    STORE.set_session_can_sign(client.cookies["bbagent"], 0)
    pending = chat("Повтори последний платёж ООО Ромашка", "test-role")
    payment("/payments/" + pending["payment"]["id"] + "/challenge", {"version": 1}, expected=403)
    STORE.set_session_can_sign(client.cookies["bbagent"], 1)
    payment("/payments/" + pending["payment"]["id"] + "/edit", {"version": 1, "purpose": "Повторная поставка"})
    assert run(pending["run_id"])["payment"]["version"] == 2
    bad = client.post("/chat", headers=headers, json={"message": "ok"})
    assert bad.status_code == 422 and isinstance(bad.json().get("detail"), str)

    # Verify RunUpdated normalization against kafka.schema.json and mx_projection payloads
    current = {"message": "Заплати ООО Ромашка 1500", "status": "working", "answer": "Обрабатываем запрос…"}
    draft_update = normalize_run_updated(current, {
        "version": 2,
        "state": "WAITING_CONFIRMATION",
        "card": {
            "payment_id": "1001", "draft_version": 1, "recipient": "ООО Ромашка",
            "account_id": "BY00UNBS30120000000000000000", "purpose": "Оплата услуг",
            "amount": "1500.00", "currency": "BYN", "fee": "0.00", "total": "1500.00",
        },
    })
    assert draft_update["message"] == "Заплати ООО Ромашка 1500"
    assert draft_update["status"] == "waiting_confirmation"
    assert draft_update["payment"]["id"] == "1001"
    assert draft_update["payment"]["account"] == "BY00UNBS30120000000000000000"

    settled_update = normalize_run_updated(draft_update, {
        "version": 5,
        "state": "PROCESSING",
        "bank_result": {
            "payment_id": "1001", "status": "SETTLED",
            "display_status": "Межбанковский расчёт завершён",
            "next_step": "Банк получателя проверяет счёт.",
            "signed_at": "2026-12-01T10:00:00Z",
            "account_balance_after": "1500.00",
        },
    })
    assert settled_update["status"] == "submitting"
    assert settled_update["bank_status"] == "Межбанковский расчёт завершён"
    assert settled_update["payment"]["id"] == "1001"
    assert settled_update["balance"] == "1500.00"

    # Verify OTP URL derivation from BBAGENT_BANK_URL and explicit BBAGENT_BANK_OTP_URL
    orig_bank_url = web_app.BANK_URL
    try:
        web_app.BANK_URL = "http://bank:8000"
        os.environ.pop("BBAGENT_BANK_OTP_URL", None)
        os.environ.pop("BBAGENT_OTP_URL", None)
        url, is_bank = web_app._resolve_otp_target("2000000020", "1001")
        assert url == "http://bank:8000/api/v1/clients/2000000020/documents/1001/otp" and is_bank
        os.environ["BBAGENT_BANK_OTP_URL"] = "http://bank:8000/api/v1/clients/{client_id}/documents/{document_id}/otp"
        url2, is_bank2 = web_app._resolve_otp_target("2000000020", "1001")
        assert url2 == url and is_bank2
    finally:
        web_app.BANK_URL = orig_bank_url
        os.environ.pop("BBAGENT_BANK_OTP_URL", None)
    original_brokers = web_app.BROKERS
    try:
        web_app.BROKERS = "unused-in-test:9092"
        resumed = chat("Почему ты так решил?", "test-kafka-resume", source["run_id"])
        event = json.loads(STORE.list_outbox(10)[-1]["body"])
        assert event["run_id"] == resumed["run_id"]
        assert event["payload"]["continuation_id"] == source["run_id"]
        other_csrf = other.get("/session").json()["csrf"]
        foreign = other.post("/chat", headers={"X-CSRF-Token": other_csrf, "Idempotency-Key": "test-foreign-run"},
                             json={"message": "Почему?", "continuation_id": source["run_id"]})
        assert foreign.status_code == 404
    finally:
        web_app.BROKERS = original_brokers
    print("BFF smoke passed")


if __name__ == "__main__":
    main()


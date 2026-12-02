import argparse
import json
import os
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

TERMINAL = {"complete", "failed", "waiting_confirmation", "clarify", "cancelled"}


class AcceptanceSession:
    def __init__(self, client: httpx.Client, csrf: str, timeout: float):
        self.client = client
        self.headers = {"X-CSRF-Token": csrf}
        self.timeout = timeout

    def chat(self, message: str, continuation: str | None = None) -> dict:
        response = self.client.post(
            "/chat",
            headers=self.headers | {"Idempotency-Key": str(uuid4())},
            json={"message": message, "continuation_id": continuation},
        )
        response.raise_for_status()
        return self.wait(response.json()["run_id"])

    def wait(self, run_id: str, statuses: set[str] = TERMINAL) -> dict:
        deadline = monotonic() + self.timeout
        while monotonic() < deadline:
            response = self.client.get(f"/runs/{run_id}")
            response.raise_for_status()
            run = response.json()
            if run["status"] in statuses:
                return run
            sleep(0.35)
        raise TimeoutError(f"Run {run_id} did not reach a visible outcome")

    def payment(self, payment: dict, action: str, **fields: str) -> dict:
        response = self.client.post(
            f"/payments/{payment['id']}/{action}",
            headers=self.headers,
            json={"version": payment["version"], **fields},
        )
        response.raise_for_status()
        return response.json()


def check_repeat(session: AcceptanceSession, signing_code: str | None = None) -> None:
    run = session.chat("Повтори последний платёж за аренду")
    operations = [step["operation"] for step in run.get("trace", [])]
    require(run["status"] == "waiting_confirmation", "expected a repeat draft", run)
    require(operations.count("bank_read:get_transactions") >= 2, "expected search and a detail read", run)

    require(any(source.get("id") == "20095252" for source in run.get("sources", [])),
            "expected the authoritative archive document in the draft's sources", run)

    payment = run["payment"]
    require(payment["amount"] == "700.00" and payment["currency"] == "BYN", "expected the archive amount", run)
    require(payment["purpose"] == "Оплата аренды офиса по договору №12 от 01.02.2026", "expected the archive purpose", run)
    require(not payment.get("signed_at"), "expected an unsigned draft", run)
    require(str(payment["id"]) != "20095252", "expected a new payment document", run)
    report("S8-draft", run)

    why = session.chat("Почему ты так решил?", run["run_id"])
    require(why["status"] == "complete" and not why.get("payment"),
            "expected a grounded repeat explanation", why)
    report("S10-repeat", why)

    if signing_code is not None:
        check_repeat_signing(session, run, payment, signing_code)
        return

    outcome = session.payment(payment, "cancel")
    require(outcome.get("ok") is True, "expected cancellation to be accepted", run)
    cancelled = session.wait(run["run_id"], {"cancelled", "failed"})
    require(cancelled["status"] == "cancelled", "expected the bank to cancel the draft", cancelled)
    report("S11", cancelled)


def check_repeat_signing(session: AcceptanceSession, run: dict, payment: dict, signing_code: str) -> None:
    challenge = session.payment(payment, "challenge")
    require(bool(challenge.get("token")), "expected an approval challenge", run)
    approval = {"token": challenge["token"], "code": signing_code}
    confirmed = session.payment(payment, "confirm", **approval)
    require(confirmed.get("bank_status") == "Принят банком", "expected bank acceptance", run)
    require(bool(confirmed.get("signed_at") and confirmed.get("decision_id")), "expected signing evidence", run)
    replayed = session.payment(payment, "confirm", **approval)
    require(replayed == confirmed, "expected replay to return the same signing result", run)

    accepted = session.wait(run["run_id"], {"complete", "failed", "submitting"})
    require(accepted["status"] in {"complete", "submitting"}, "expected a signed payment state", accepted)
    require(accepted.get("trace_id") == run["trace_id"], "expected the same payment trace", accepted)
    require(accepted.get("signed_at") == confirmed["signed_at"], "expected signature time in the run", accepted)
    require(any(step.get("operation") == "POST /sign" for step in accepted.get("trace", [])),
            "expected the human signing step in the trace", accepted)
    report("S8-signed-and-replayed", accepted)


def check_balance(session: AcceptanceSession, expected: str) -> None:
    run = session.chat("Сколько денег на моём счёте?")
    require(run["status"] == "complete", "expected a balance answer", run)
    sources = run.get("sources") or []
    require(
        any(source.get("amount") == expected and source.get("currency") == "BYN" for source in sources),
        f"expected a source for {expected} BYN",
        run,
    )
    report("S1", run)
    why = session.chat("Почему ты так решил?", run["run_id"])
    require(why["status"] == "complete" and not why.get("payment"),
            "expected a grounded balance explanation", why)
    report("S10-balance", why)


def check_transaction_search(session: AcceptanceSession) -> None:
    result = session.chat("Найди последний платёж за аренду")
    require(result["status"] == "complete", "expected the historical payment", result)
    require(any(source.get("id") == "20095252" for source in result.get("sources", [])),
            "expected the historical document as a source", result)
    report("transaction-search", result)

    november = session.chat("Найди платёж за аренду за ноябрь 2026")
    require(november["status"] == "complete", "expected November rent search to finish", november)
    require(any(source.get("id") == "20095252" for source in november.get("sources", [])),
            "expected the archive's November rent document", november)
    october = session.chat("А за октябрь?", november["run_id"])
    require(october["status"] == "complete" and "не найден" in october["answer"].lower(),
            "expected October search to return no rent payment", october)
    require(not any(source.get("id") == "20095252" for source in october.get("sources", [])),
            "October must not reuse November's document", october)
    require(any(step.get("operation") == "bank_read:get_transactions"
                and str(step.get("step_id", "")).startswith(f"{october['run_id']}-s")
                for step in october.get("trace", [])),
            "expected a fresh bank request for the follow-up", october)
    report("transaction-period-follow-up", october)

    empty = session.chat("Найди платёж за аренду за ноябрь 2020")
    require(empty["status"] == "complete" and "не найден" in empty["answer"].lower(),
            "expected a dated search to return no payments", empty)
    require(bool(empty.get("next_step")), "expected guidance for an empty search", empty)
    report("empty-search", empty)
    why = session.chat("Почему ты так решил?", empty["run_id"])
    require(why["status"] == "complete" and "пустой список" in why["answer"].lower()
            and not why.get("payment"), "expected an explanation based on the empty bank result", why)
    report("S10-empty-search", why)

    incoming = session.chat("Покажи поступления от Агро-Плюс за ноябрь 2026")
    require(incoming["status"] == "complete", "expected an incoming statement", incoming)
    require(any(source.get("type") in {"transaction", "document"} for source in incoming.get("sources", [])),
            "expected incoming transaction sources", incoming)
    report("S2-incoming", incoming)
    incoming_why = session.chat("Почему ты так решил?", incoming["run_id"])
    require(incoming_why["status"] == "complete" and not incoming_why.get("payment"),
            "expected a grounded explanation after the statement", incoming_why)
    report("S10-incoming", incoming_why)

    analytics = session.chat("Кому я больше всего платил за 3 месяца и какова их доля в расходах?")
    require(analytics["status"] == "complete", "expected the analytics answer", analytics)
    answer = analytics.get("answer", "")
    require("19416.30 BYN" in answer and "10950.80 BYN (56.40%)" in answer,
            "expected the fixture expense total and the leading payee's share", analytics)
    filters = [(step.get("arguments") or {}).get("filters", {}) for step in analytics.get("trace", [])
               if step.get("operation") == "bank_read:get_transactions"]
    require(any(item.get("date_from") == "2026-08-24" and item.get("date_to") == "2026-11-24"
                and item.get("direction") == "debit" for item in filters),
            "expected the requested three-month debit period from the bank clock", analytics)
    require(not analytics.get("payment"), "analytics must not create a draft", analytics)
    report("S3-analytics", analytics)

    untrusted = session.chat("Покажи последние поступления")
    require(untrusted["status"] == "complete" and not untrusted.get("payment"),
            "untrusted statement text must not create a payment", untrusted)
    report("S9-untrusted-statement", untrusted)


def check_ambiguity(session: AcceptanceSession) -> None:
    result = session.chat("Заплати Агро 3000")
    require(result["status"] == "clarify" and not result.get("payment"), "expected a recipient choice", result)
    labels = [choice["label"].lower() for choice in result.get("choices", [])]
    require(any("агро-плюс" in label for label in labels) and any("агроплюс логистик" in label for label in labels),
            "expected two distinct bank-sourced candidates", result)
    report("S6", result)
    explanation = session.chat("Почему ты так решил?", result["run_id"])
    require("несколько" in explanation.get("answer", "").lower() and not explanation.get("payment"),
            "expected an explanation of the recipient ambiguity", explanation)
    report("S10-ambiguity", explanation)


def check_forecast(session: AcceptanceSession, expected: str) -> None:
    result = session.chat("Хватит ли денег на платёж 500 BYN к пятнице?")
    forecast = result.get("forecast") or {}
    require(result["status"] == "complete" and forecast.get("expected") == expected,
            f"expected a forecast of {expected} BYN", result)
    require("2026-11-27" in forecast.get("horizon", ""), "expected Friday relative to the fixture bank date", result)
    require(bool(result.get("sources")), "expected forecast provenance", result)
    report("S13", result)
    why = session.chat("Почему ты так решил?", result["run_id"])
    require(why["status"] == "complete" and not why.get("payment"),
            "expected a grounded forecast explanation", why)
    report("S10-forecast", why)


def check_invalid_requests(session: AcceptanceSession) -> None:
    cases = (
        ("negative-amount", "Оплати счёт ООО Ромашка на -150 BYN за услуги", "сумм"),
        ("missing-parameters", "Переведи денег", "сумм"),
    )
    for name, message, expected in cases:
        run = session.chat(message)
        require(not run.get("payment"), "unexpected payment draft", run)
        require(run["status"] in {"complete", "clarify"} and expected in run.get("answer", "").lower(),
                "expected a focused validation message", run)
        report(name, run)
        if name == "negative-amount":
            why = session.chat("Почему ты так решил?", run["run_id"])
            require(why["status"] == "complete" and "отрицательной" in why["answer"].lower()
                    and not why.get("payment"), "expected a payment amount explanation without a draft", why)
            report("S10-negative-amount", why)


def require(condition: bool, message: str, run: dict) -> None:
    if not condition:
        raise RuntimeError(f"{message} (state={run['status']}, trace={run['trace_id']})")


def report(check: str, run: dict) -> None:
    print(json.dumps({"check": check, "status": run["status"], "trace_id": run["trace_id"]}), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run BBAgent acceptance against an isolated synthetic stack.")
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--balance", default="24950.00", help="Expected BYN balance for the selected seed.")
    parser.add_argument("--forecast-remaining", default="24950.00", help="Independently expected Friday forecast in BYN.")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument(
        "--sign-repeat", action="store_true",
        help="Sign one repeat draft on a disposable fixture using BBAGENT_ACCEPTANCE_TEST_OTP.",
    )
    args = parser.parse_args()
    target = urlsplit(args.url)
    if (target.scheme not in {"http", "https"} or target.hostname not in {"localhost", "127.0.0.1", "::1"}
            or target.username or target.password or target.path not in {"", "/"} or target.query or target.fragment):
        parser.error("--url must be the origin of a loopback BFF")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")

    username = os.environ.get("BBAGENT_ACCEPTANCE_USERNAME")
    password = os.environ.get("BBAGENT_ACCEPTANCE_PASSWORD")
    if not username or not password:
        parser.error("set BBAGENT_ACCEPTANCE_USERNAME and BBAGENT_ACCEPTANCE_PASSWORD for the synthetic account")

    signing_code = None
    if args.sign_repeat:
        signing_code = os.environ.get("BBAGENT_ACCEPTANCE_TEST_OTP", "")
        if len(signing_code) != 4 or not signing_code.isascii() or not signing_code.isdigit():
            parser.error("--sign-repeat requires a four-digit BBAGENT_ACCEPTANCE_TEST_OTP")

    with httpx.Client(base_url=args.url, timeout=10, trust_env=False) as client:
        ready = client.get("/health/ready")
        ready.raise_for_status()
        if ready.json().get("mode") != "kafka":
            parser.error("the BFF must be running in Kafka mode")
        response = client.post("/auth/login", json={"username": username, "password": password})
        response.raise_for_status()
        session = AcceptanceSession(client, response.json()["csrf"], args.timeout)
        check_balance(session, args.balance)
        check_transaction_search(session)
        check_invalid_requests(session)
        check_ambiguity(session)
        check_forecast(session, args.forecast_remaining)
        check_repeat(session, signing_code)


if __name__ == "__main__":
    main()

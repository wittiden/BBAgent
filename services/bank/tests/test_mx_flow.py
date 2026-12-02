from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from lxml import etree
from psycopg import sql

from mx_demo.api import create_app
from mx_demo.domain import (
    DEMO_CLIENT_ID,
    DIRECTOR_ID,
    Actor,
    PaymentError,
    fixture_party,
)
from mx_demo.mx import PAIN, REPORT, RETURN, TRANSFER, InvalidMx, namespace

SCHEMAS = Path(__file__).resolve().parents[1] / "app" / "mx_schemas"
API = "/api/demo/payments"
ACTOR = Actor(DEMO_CLIENT_ID, DIRECTOR_ID, True)
PASSWORD = "director-test-pass"
ACCOUNTANT_PASSWORD = "accountant-test-pass"


@pytest.fixture
def app(bank_test_url):
    schema = f"mx_demo_test_{uuid4().hex}"
    application = create_app(
        bank_test_url,
        SCHEMAS,
        uuid4().hex.encode(),
        PASSWORD,
        ACCOUNTANT_PASSWORD,
        db_schema=schema,
        worker_delay=0,
        start_worker=False,
    )
    try:
        yield application
    finally:
        with psycopg.connect(bank_test_url, autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))



@pytest.fixture
def client(app):
    with TestClient(app) as test:
        login(test)
        yield test


def login(client, role="director", password=PASSWORD):
    result = client.post("/api/demo/session", json={"role": role, "password": password})
    assert result.status_code == 200
    client.headers["X-CSRF-Token"] = result.json()["csrf"]


def draft(client, recipient="regular", amount="1500.00", payer=1, key=None):
    request = {
        "payer_iban": fixture_party("a", "AAAA", payer).iban,
        "recipient_id": recipient,
        "amount": amount,
        "purpose": "Оплата\u200b по договору №12 & услуги",
    }
    return client.post(
        API, json=request, headers={"X-Idempotency-Key": key or str(uuid4())}
    )


def issue(client, payment_id, version):
    endpoint = f"{API}/{payment_id}"
    challenge = client.post(endpoint + "/otp", json={"draft_version": version})
    assert challenge.status_code == 200, challenge.text
    assert set(challenge.json()) == {"expires_at"}
    message = client.post(endpoint + "/test-sms")
    assert message.status_code == 200
    return message.json()["code"]


def sign(client, payment_id, version, otp, key=None):
    return client.post(
        f"{API}/{payment_id}/sign",
        json={
            "draft_version": version,
            "signerId": DIRECTOR_ID,
            "signType": "OTP_SMS",
            "signature": otp,
        },
        headers={"X-Idempotency-Key": key or str(uuid4())},
    )


def advance(app, steps):
    for _ in range(steps):
        assert app.state.workflow.advance_one()


def payment(client, payment_id):
    return client.get(f"{API}/{payment_id}").json()


def xml(client, payment_id, version):
    response = client.get(f"{API}/{payment_id}/mx/{version}")
    assert response.status_code == 200
    schema = etree.XMLSchema(etree.parse(str(SCHEMAS / f"{version}.xsd")))
    root = etree.fromstring(response.content)
    schema.assertValid(root)
    assert etree.QName(root).namespace == namespace(version)
    return root


def value(root, path):
    return root.findtext(path, namespaces={"": etree.QName(root).namespace})


def test_settlement_and_credit_are_separate_and_reconciled(app, client):
    response = draft(client)
    assert response.status_code == 201
    created = response.json()
    payment_id = created["payment_id"]
    assert created["account_balance_after"] == "3000.00"
    assert created["bookings"] == []
    otp = issue(client, payment_id, 1)
    signed = sign(client, payment_id, 1, otp)
    assert signed.status_code == 200, signed.text
    assert signed.json()["status"] == "SIGNED"
    assert signed.json()["bank_accepted_at"] is None
    pain = xml(client, payment_id, PAIN)
    assert value(pain, ".//EndToEndId") == payment_id
    assert value(pain, ".//InstdAmt") == "1500.00"
    assert value(pain, ".//Ustrd") == "Оплата по договору №12 & услуги"

    advance(app, 1)
    accepted = payment(client, payment_id)
    assert accepted["status"] == "ACCEPTED_BY_BANK"
    assert accepted["account_balance_after"] == "1500.00"
    transfer = xml(client, payment_id, TRANSFER)
    assert value(transfer, ".//GrpHdr/InstgAgt/FinInstnId/BICFI") == "AAAABY2X"
    assert value(transfer, ".//Cdtr/Nm") == "ООО Бета и Гамма"
    advance(app, 2)
    settled = payment(client, payment_id)
    assert settled["status"] == "SETTLED"
    assert settled["credited_at"] is None
    assert value(xml(client, payment_id, REPORT), ".//TxSts") == "ACSC"

    advance(app, 2)
    credited = payment(client, payment_id)
    assert credited["status"] == "CREDITED"
    assert credited["reconciliation"] == "MATCHED"
    assert [
        (entry["entry_type"], entry["amount"]) for entry in credited["bookings"]
    ] == [
        ("DEBIT", "-1500.00"),
        ("CREDIT", "1500.00"),
    ]
    assert not app.state.workflow.advance_one()
    events = client.get(f"{API}/{payment_id}/event-history?after=2").json()
    assert [event["payload"]["status"] for event in events] == [
        "ACCEPTED_BY_BANK",
        "SENT_TO_BISS",
        "SETTLED",
        "CREDITED",
        "CREDITED",
    ]
    assert all(event["trace_id"] == created["trace_id"] for event in events)
    assert all(
        event["causation_id"] == previous["event_id"]
        for previous, event in zip(events[:-1], events[1:], strict=True)
    )
    assert all(
        otp not in {str(value) for value in event["payload"].values()}
        for event in events
    )

    repeated = client.post(
        API,
        json={"source_payment_id": payment_id},
        headers={"X-Idempotency-Key": str(uuid4())},
    ).json()
    assert repeated["document_id"] != credited["document_id"]
    assert repeated["source_document_id"] == credited["document_id"]
    assert repeated["status"] == "AWAITING_CONFIRMATION"
    assert repeated["payment"] == credited["payment"]
    assert repeated["bookings"] == []


@pytest.mark.parametrize(
    ("recipient", "steps", "final", "reason", "expected_entries"),
    [
        ("closed", 6, "RETURNED", "ACCOUNT_CLOSED", ["DEBIT", "RETURN"]),
        ("biss-reject", 3, "REJECTED", "PURPOSE_NOT_ALLOWED", ["DEBIT", "REVERSAL"]),
    ],
)
def test_returns_and_biss_rejection(
    app, client, recipient, steps, final, reason, expected_entries
):
    payment_id = draft(client, recipient).json()["payment_id"]
    assert sign(client, payment_id, 1, issue(client, payment_id, 1)).status_code == 200
    advance(app, steps)
    result = payment(client, payment_id)
    assert (
        result["status"],
        result["reason_code"],
        result["account_balance_after"],
    ) == (final, reason, "3000.00")
    assert [entry["entry_type"] for entry in result["bookings"]] == expected_entries
    if recipient == "closed":
        returned = xml(client, payment_id, RETURN)
        assert value(returned, ".//OrgnlMsgId") == f"T-{payment_id}"
        assert value(returned, ".//RtrRsnInf/Rsn/Cd") == "AC04"
        assert result["reconciliation"] == "MATCHED"
    else:
        assert value(xml(client, payment_id, REPORT), ".//TxSts") == "RJCT"
        assert result["settled_at"] is None


def test_review_and_new_balance_check_at_abs(app, client):
    payment_id = draft(client, recipient="review").json()["payment_id"]
    assert sign(client, payment_id, 1, issue(client, payment_id, 1)).status_code == 200
    advance(app, 1)
    held = payment(client, payment_id)
    assert held["status"] == "ON_HOLD"
    assert held["bookings"] == []
    evidence = {"approved": True, "reference": "DOG-12", "evidence_type": "contract"}
    assert client.post(f"{API}/{payment_id}/review", json=evidence).status_code == 200
    assert client.post(f"{API}/{payment_id}/review", json=evidence).status_code == 409
    with app.state.workflow.storage.transaction(write=True) as db:
        db.execute(
            "UPDATE accounts SET reserved_minor = %s WHERE iban = %s",
            (250_000, held["payment"]["payer"]["iban"]),
        )
    advance(app, 1)
    result = payment(client, payment_id)
    assert (result["status"], result["reason_code"], result["bookings"]) == (
        "REJECTED",
        "INSUFFICIENT_FUNDS",
        [],
    )


def test_wrong_role_version_bad_otp_and_distinct_sign_retries(app, client):
    payment_id = draft(client).json()["payment_id"]
    otp = issue(client, payment_id, 1)
    with TestClient(app) as accountant:
        login(accountant, "accountant", ACCOUNTANT_PASSWORD)
        assert sign(accountant, payment_id, 1, otp).status_code == 403
        assert (
            accountant.post(
                f"{API}/{payment_id}/otp", json={"draft_version": 1}
            ).status_code
            == 403
        )
    original = payment(client, payment_id)
    edit = {
        "payer_iban": original["payment"]["payer"]["iban"],
        "recipient_id": "regular",
        "amount": "1250.00",
        "purpose": "Уточнённые реквизиты",
    }
    assert (
        client.patch(f"{API}/{payment_id}?version=1", json=edit).json()["draft_version"]
        == 2
    )
    assert sign(client, payment_id, 1, otp).status_code == 409
    assert sign(client, payment_id, 2, otp).json()["code"] == "OTP_UNAVAILABLE"
    otp2 = issue(client, payment_id, 2)
    wrong = f"{(int(otp2) + 1) % 10_000:04d}"
    assert sign(client, payment_id, 2, wrong).json()["code"] == "OTP_INVALID"
    key = str(uuid4())
    assert sign(client, payment_id, 2, otp2, key).json()["status"] == "SIGNED"
    assert sign(client, payment_id, 2, otp2, key).json()["status"] == "SIGNED"
    assert (
        sign(client, payment_id, 2, wrong, key).json()["code"] == "IDEMPOTENCY_CONFLICT"
    )
    assert sign(client, payment_id, 2, otp2).status_code == 409
    advance(app, 5)
    assert payment(client, payment_id)["account_balance_after"] == "1750.00"


def test_idempotent_creation_cross_tenant_and_expired_code(app, client):
    request_key = str(uuid4())
    item = draft(client, key=request_key).json()
    payment_id = item["payment_id"]
    assert draft(client, key=request_key).json()["payment_id"] == payment_id
    assert draft(client, amount="1.00", key=request_key).status_code == 409
    other = Actor("foreign", ACTOR.user_id, True)
    with pytest.raises(PaymentError, match="Платёж не найден"):
        app.state.payments.get(other, payment_id)
    otp = issue(client, payment_id, 1)
    with app.state.workflow.storage.transaction(write=True) as db:
        db.execute(
            "UPDATE challenges SET expires_at = 0 WHERE payment_id = %s", (payment_id,)
        )
    assert sign(client, payment_id, 1, otp).json()["code"] == "OTP_UNAVAILABLE"
    assert payment(client, payment_id)["bookings"] == []
    assert (
        client.post(f"{API}/{payment_id}/cancel", json={"draft_version": 1}).json()[
            "status"
        ]
        == "CANCELLED"
    )
    assert not app.state.workflow.advance_one()


def test_transaction_serializes_concurrent_worker_and_sign_retries(app, client):
    payment_id = draft(client, amount="500000.00", payer=2).json()["payment_id"]
    otp = issue(client, payment_id, 1)
    same_key = str(uuid4())
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: app.state.payments.sign(ACTOR, payment_id, 1, otp, same_key),
                range(8),
            )
        )
        assert {result["status"] for result in results} == {"SIGNED"}
        list(pool.map(lambda _: app.state.workflow.advance_one(), range(16)))
    result = payment(client, payment_id)
    assert result["account_balance_after"] == "500000.00"
    assert [entry["entry_type"] for entry in result["bookings"]] == ["DEBIT", "CREDIT"]


def test_saved_job_survives_restart_and_corrupt_message_is_rejected(app, client):
    payment_id = draft(client).json()["payment_id"]
    assert sign(client, payment_id, 1, issue(client, payment_id, 1)).status_code == 200
    with app.state.workflow.storage.transaction(write=True) as db:
        db.execute(
            "UPDATE mx_messages SET xml = %s WHERE payment_id = %s AND version = %s",
            (b"<Document/>", payment_id, PAIN),
        )
    restarted = create_app(
        app.state.workflow.storage.database_url,
        SCHEMAS,
        uuid4().hex.encode(),
        PASSWORD,
        db_schema=app.state.workflow.storage.schema,
        worker_delay=0,
        start_worker=False,
    )
    advance(restarted, 1)
    result = payment(client, payment_id)
    assert (result["status"], result["reason_code"], result["bookings"]) == (
        "REJECTED",
        "INVALID_MX",
        [],
    )


def test_invalid_amount_lookup_and_dtd_are_rejected(app, client):
    assert draft(client, amount="-1.00").json()["code"] == "INVALID_AMOUNT"
    assert draft(client, amount="3000.01").json()["code"] == "INSUFFICIENT_FUNDS"
    assert draft(client, recipient="missing").json()["code"] == "RECIPIENT_NOT_FOUND"
    with app.state.workflow.storage.transaction(write=True) as db:
        db.execute(
            "UPDATE accounts SET bic = %s WHERE iban = %s",
            ("AAAABY2X", fixture_party("b", "BBBB", 1).iban),
        )
    assert draft(client).json()["code"] == "INVALID_REQUISITES"
    with pytest.raises(InvalidMx):
        app.state.workflow.codec.validate(
            PAIN, b'<!DOCTYPE Document [<!ENTITY x "x">]><Document>&x;</Document>'
        )


def test_reconciliation_flags_invalid_biss_confirmation(app, client):
    payment_id = draft(client).json()["payment_id"]
    assert sign(client, payment_id, 1, issue(client, payment_id, 1)).status_code == 200
    advance(app, 4)
    with app.state.workflow.storage.transaction(write=True) as db:
        db.execute(
            "UPDATE mx_messages SET xml = %s WHERE payment_id = %s AND version = %s",
            (b"<Document/>", payment_id, REPORT),
        )
    advance(app, 1)
    result = payment(client, payment_id)
    assert result["status"] == "CREDITED"
    assert result["reconciliation"] == "EXCEPTION"
    assert result["reason_code"] == "RECONCILIATION_DIFFERENCE"


def test_approval_moves_held_payment_through_biss(app, client):
    payment_id = draft(client, recipient="review").json()["payment_id"]
    assert sign(client, payment_id, 1, issue(client, payment_id, 1)).status_code == 200
    advance(app, 1)
    assert payment(client, payment_id)["status"] == "ON_HOLD"
    result = client.post(
        f"{API}/{payment_id}/review",
        json={"approved": True, "reference": "DOG-16", "evidence_type": "invoice"},
    )
    assert result.status_code == 200
    advance(app, 5)
    result = payment(client, payment_id)
    assert (result["status"], result["reconciliation"]) == ("CREDITED", "MATCHED")

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from lxml import etree

from app.api import create_app
from app.errors import BankError
from app.mx.codec import PAIN, REPORT, RETURN, TRANSFER
from app.profile_grpc.models import BankUser
from app.store import BankStore

COORDINATOR_DIR = Path(__file__).resolve().parents[2] / "coordinator"
if str(COORDINATOR_DIR) not in sys.path:
    sys.path.insert(0, str(COORDINATOR_DIR))

from mx_projection import status_update  # noqa: E402

REQUEST_ID = "7bc0d13f-4911-4aeb-894e-83c258c628c1"
CLIENT_ID = 2000000020
ACCOUNT = "BY02BPSB30121962750139330010"


@pytest.fixture
def mx_client(bank_store: BankStore) -> Iterator[TestClient]:
    store = bank_store

    class _FakeProfile:
        async def resolve_user(self, access_token: str, request_id: str) -> BankUser:
            del request_id
            if access_token == "admin-token":
                return BankUser(
                    user_id="admin-sub",
                    username="bank-admin",
                    bank_client_id=0,
                    bank_user_id=0,
                    position_id=0,
                    roles=frozenset({"BANK_ADMIN"}),
                    sign_limit="",
                    signature_level="",
                    can_sign=False,
                )
            if access_token == "user-token":
                return BankUser(
                    user_id="user-sub",
                    username="director",
                    bank_client_id=CLIENT_ID,
                    bank_user_id=30700047,
                    position_id=1100000025,
                    roles=frozenset({"CLIENT_ADMIN"}),
                    sign_limit="1000000.00",
                    signature_level="FIRST",
                    can_sign=True,
                    phone="+375291112233",
                )
            raise BankError(401, "INVALID_ACCESS_TOKEN", "Invalid token")

        async def ready(self, timeout_seconds: float = 1.0) -> bool:
            del timeout_seconds
            return True

        async def close(self) -> None:
            return None

    app = create_app(store, _FakeProfile())
    with TestClient(app) as test_client:
        yield test_client
    store.close()


def _h(token: str = "user-token", **extra: str) -> dict[str, str]:
    return {"X-Request-ID": REQUEST_ID, "Authorization": f"Bearer {token}", **extra}


def _create_draft_for_cp(
    client: TestClient, *, name: str, unp: str, iban: str, bic: str, bank: str, amount: str = "1500.00"
) -> int:
    created = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents",
        headers=_h(**{"X-Idempotency-Key": str(uuid4())}),
        json={"docType": "PAYDOCBY", "serviceType": "INTERNET_CLIENT", "customerCreatorId": 30700047},
    )
    assert created.status_code == 201
    doc_id = int(created.json()["id"])
    patched = client.patch(
        f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}",
        headers=_h(),
        json={
            "attributes": [
                {"enumName": "PAYMENT_TYPE", "value": "1"},
                {"enumName": "PAYMENT_URGENCY", "value": "21"},
                {"enumName": "CHARGES_TYPE", "value": "1"},
                {"enumName": "COMMON_COLUMNS_DOC_DATE", "value": "24.11.2026"},
                {"enumName": "COMMON_COLUMNS_DOC_NUMBER", "value": f"MX-{doc_id}"},
                {"enumName": "COMMON_COLUMNS_CUSTOMER_ACCOUNT", "value": ACCOUNT},
                {"enumName": "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE", "value": "933"},
                {"enumName": "COMMON_COLUMNS_AMOUNT", "value": amount},
                {"enumName": "PAYMENT_PURPOSE", "value": "Оплата по договору №12 за услуги"},
                {"enumName": "COMMON_COLUMNS_CONTRAGENT", "value": name},
                {"enumName": "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER", "value": unp},
                {"enumName": "COMMON_COLUMNS_CONTRAGENT_ACCOUNT", "value": iban},
                {"enumName": "CONTRAGENT_BANK_NAME", "value": bank},
                {"enumName": "COMMON_COLUMNS_CONTRAGENT_BANK_BIC", "value": bic},
                {"enumName": "COMMON_COLUMNS_CONTRAGENT_BANK_COUNTRY_CODE", "value": "112"},
            ]
        },
    )
    assert patched.status_code == 200
    assert patched.json()["status"]["id"] == 17010
    return doc_id


def _sign(client: TestClient, doc_id: int) -> None:
    otp = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/otp",
        headers=_h(),
        json={"signerId": 30700047},
    )
    assert otp.status_code == 201
    signed = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/sign",
        headers=_h(**{"X-Idempotency-Key": str(uuid4())}),
        json={
            "signerId": 30700047,
            "postClientSignerId": 1100000025,
            "signType": "OTP_SMS",
            "signature": "1234",
        },
    )
    assert signed.status_code == 200


def test_mx_full_interbank_lifecycle_and_coordinator_projection(mx_client: TestClient) -> None:
    assert mx_client.post("/admin/reset", headers=_h("admin-token"), json={"scenario": "S4"}).status_code == 200
    doc_id = _create_draft_for_cp(
        mx_client,
        name="ООО Бета и Гамма",
        unp="290000101",
        iban="BY73BBBB30120000000000000001",
        bic="BBBBBY2X",
        bank="ОАО 'ТЕСТОВЫЙ БАНК ПОЛУЧАТЕЛЯ'",
        amount="1500.00",
    )
    _sign(mx_client, doc_id)

    summary = mx_client.get(f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/mx", headers=_h()).json()
    assert summary["status"] == "ACCEPTED_BY_BANK"
    assert summary["mx"] == [PAIN, TRANSFER] or set(summary["mx"]) == {PAIN, TRANSFER}

    pain_xml = mx_client.get(
        f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/mx/{PAIN}", headers=_h()
    )
    assert pain_xml.status_code == 200
    assert etree.fromstring(pain_xml.content).tag.endswith("Document")

    # Advance ACCEPTED -> SENT_TO_BISS -> SETTLED -> CREDITED (with reconciliation)
    for expected_status in ("SENT_TO_BISS", "SETTLED", "CREDITED"):
        adv = mx_client.post(
            f"/admin/documents/{doc_id}/mx/advance", headers=_h("admin-token")
        )
        assert adv.status_code == 200
        assert adv.json()["status"] == expected_status

    final_summary = mx_client.get(
        f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/mx", headers=_h()
    ).json()
    assert final_summary["reconciliation"] == "MATCHED"
    assert {b["entry_type"] for b in final_summary["bookings"]} == {"DEBIT", "CREDIT"}
    assert mx_client.get(
        f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/mx/{REPORT}", headers=_h()
    ).status_code == 200

    bal = mx_client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=_h()).json()
    assert bal["balance"] == "1500.00"
    assert bal["available"] == "1500.00"

    events = mx_client.get(
        f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/events", headers=_h()
    ).json()
    assert [e["payload"]["status"] for e in events] == [
        "ACCEPTED_BY_BANK",
        "SENT_TO_BISS",
        "SETTLED",
        "CREDITED",
        "CREDITED",
    ]
    # Every emitted event must be accepted by coordinator's mx_projection.status_update!
    for event in events:
        run_updated = status_update(event)
        assert run_updated is not None
        assert run_updated["type"] == "RunUpdated"

    outbox = mx_client.get("/admin/outbox", headers=_h("admin-token")).json()
    assert len(outbox) >= 5


def test_mx_on_hold_review_and_approval(mx_client: TestClient) -> None:
    doc_id = _create_draft_for_cp(
        mx_client,
        name="ООО Контракт",
        unp="290000102",
        iban="BY46BBBB30120000000000000002",
        bic="BBBBBY2X",
        bank="ОАО 'ТЕСТОВЫЙ БАНК ПОЛУЧАТЕЛЯ'",
    )
    _sign(mx_client, doc_id)
    held = mx_client.get(f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/mx", headers=_h()).json()
    assert held["status"] == "ON_HOLD"
    assert held["reason_code"] == "DOCUMENT_REVIEW"

    reviewed = mx_client.post(
        f"/admin/documents/{doc_id}/mx/review",
        headers=_h("admin-token"),
        json={"approved": True, "evidence_type": "contract", "reference": "DOG-12"},
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["status"] == "ACCEPTED_BY_BANK"


def test_mx_closed_recipient_generates_pacs004_return(mx_client: TestClient) -> None:
    assert mx_client.post("/admin/reset", headers=_h("admin-token"), json={"scenario": "S4"}).status_code == 200
    doc_id = _create_draft_for_cp(
        mx_client,
        name="ООО Закрытый счёт",
        unp="290000103",
        iban="BY19BBBB30120000000000000003",
        bic="BBBBBY2X",
        bank="ОАО 'ТЕСТОВЫЙ БАНК ПОЛУЧАТЕЛЯ'",
        amount="1500.00",
    )
    _sign(mx_client, doc_id)
    for expected in ("SENT_TO_BISS", "SETTLED", "RETURN_PENDING", "RETURNED"):
        res = mx_client.post(f"/admin/documents/{doc_id}/mx/advance", headers=_h("admin-token"))
        assert res.status_code == 200
        assert res.json()["status"] == expected

    summary = mx_client.get(f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/mx", headers=_h()).json()
    assert summary["reconciliation"] == "MATCHED"
    assert {b["entry_type"] for b in summary["bookings"]} == {"DEBIT", "RETURN"}
    assert mx_client.get(
        f"/api/v1/clients/{CLIENT_ID}/documents/{doc_id}/mx/{RETURN}", headers=_h()
    ).status_code == 200
    bal = mx_client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=_h()).json()
    assert bal["balance"] == "3000.00"
    assert bal["available"] == "3000.00"


def test_mx_biss_rejection_reverses_and_leaves_balance_intact(mx_client: TestClient) -> None:
    assert mx_client.post("/admin/reset", headers=_h("admin-token"), json={"scenario": "S4"}).status_code == 200
    doc_id = _create_draft_for_cp(
        mx_client,
        name="ООО Контроль BISS",
        unp="290000104",
        iban="BY89BBBB30120000000000000004",
        bic="BBBBBY2X",
        bank="ОАО 'ТЕСТОВЫЙ БАНК ПОЛУЧАТЕЛЯ'",
        amount="1500.00",
    )
    _sign(mx_client, doc_id)
    assert mx_client.post(f"/admin/documents/{doc_id}/mx/advance", headers=_h("admin-token")).json()["status"] == "SENT_TO_BISS"
    rejected = mx_client.post(f"/admin/documents/{doc_id}/mx/advance", headers=_h("admin-token")).json()
    assert rejected["status"] == "REJECTED"
    assert rejected["reason_code"] == "PURPOSE_NOT_ALLOWED"
    assert {b["entry_type"] for b in rejected["bookings"]} == {"DEBIT", "REVERSAL"}
    bal = mx_client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=_h()).json()
    assert bal["balance"] == "3000.00"
    assert bal["available"] == "3000.00"

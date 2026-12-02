from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.errors import BankError
from app.profile_grpc.client import BankUser
from app.sms import SmsDeliveryError
from app.store import BankStore

REQUEST_ID = "7bc0d13f-4911-4aeb-894e-83c258c628c1"
ACCOUNT = "BY02BPSB30121962750139330010"
CLIENT_ID = 2000000020


class RecordingSmsGateway:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def send(self, phone: str, code: str) -> None:
        self.messages.append((phone, code))


@pytest.fixture
def client(bank_store: BankStore) -> Iterator[TestClient]:
    store = bank_store

    class FakeProfileIdentityClient:
        async def resolve_user(self, access_token: str, request_id: str) -> BankUser:
            if access_token == "admin-token":
                return BankUser(
                    user_id="admin-sub",
                    username="bank-admin",
                    bank_client_id=0,
                    bank_user_id=0,
                    position_id=0,
                    roles=frozenset({"admin"}),
                    sign_limit="",
                    signature_level="",
                    can_sign=False,
                )
            if access_token == "second-user-token":
                return BankUser(
                    user_id="second-user-sub",
                    username="second-accountant",
                    bank_client_id=CLIENT_ID,
                    bank_user_id=30700048,
                    position_id=1100000025,
                    roles=frozenset({"CLIENT_ACCOUNTANT"}),
                    sign_limit="5000.00",
                    signature_level="FIRST",
                    can_sign=True,
                    phone="+375291112244",
                )
            if access_token == "viewer-token":
                return BankUser(
                    user_id="viewer-sub",
                    username="viewer",
                    bank_client_id=CLIENT_ID,
                    bank_user_id=30700049,
                    position_id=1100000030,
                    roles=frozenset({"CLIENT_USER"}),
                    sign_limit="",
                    signature_level="",
                    can_sign=False,
                )
            if access_token == "no-phone-token":
                return BankUser(
                    user_id="no-phone-sub",
                    username="no-phone",
                    bank_client_id=CLIENT_ID,
                    bank_user_id=30700047,
                    position_id=1100000025,
                    roles=frozenset({"CLIENT_ACCOUNTANT"}),
                    sign_limit="5000.00",
                    signature_level="FIRST",
                    can_sign=True,
                )
            if access_token != "user-token":
                raise BankError(401, "INVALID_ACCESS_TOKEN", "Invalid access token")
            return BankUser(
                user_id="user-sub",
                username="demo-user",
                bank_client_id=CLIENT_ID,
                bank_user_id=30700047,
                position_id=1100000025,
                roles=frozenset({"CLIENT_ACCOUNTANT"}),
                sign_limit="5000.00",
                signature_level="FIRST",
                can_sign=True,
                phone="+375291112233",
            )

        async def close(self) -> None:
            return None

        async def ready(self, timeout_seconds: float = 1.0) -> bool:
            return True

    app = create_app(store, FakeProfileIdentityClient(), RecordingSmsGateway())
    with TestClient(app) as test_client:
        yield test_client
    store.close()


def headers(**extra: str) -> dict[str, str]:
    return {
        "X-Request-ID": REQUEST_ID,
        "Authorization": "Bearer user-token",
        **extra,
    }


def admin_headers(**extra: str) -> dict[str, str]:
    return {
        "X-Request-ID": REQUEST_ID,
        "Authorization": "Bearer admin-token",
        **extra,
    }


def payment_attributes(amount: str = "1500.00") -> list[dict[str, str]]:
    return [
        {"enumName": "PAYMENT_TYPE", "value": "1"},
        {"enumName": "PAYMENT_URGENCY", "value": "21"},
        {"enumName": "CHARGES_TYPE", "value": "1"},
        {"enumName": "COMMON_COLUMNS_DOC_DATE", "value": "24.11.2026"},
        {"enumName": "COMMON_COLUMNS_DOC_NUMBER", "value": "TEST-001"},
        {"enumName": "COMMON_COLUMNS_CUSTOMER_ACCOUNT", "value": ACCOUNT},
        {"enumName": "COMMON_COLUMNS_CUSTOMER_CURRENCY_CODE", "value": "933"},
        {"enumName": "COMMON_COLUMNS_AMOUNT", "value": amount},
        {"enumName": "PAYMENT_PURPOSE", "value": "Оплата по договору"},
        {"enumName": "COMMON_COLUMNS_CONTRAGENT", "value": "ООО Ромашка"},
        {"enumName": "COMMON_COLUMNS_CONTRAGENT_IDENTIFICATION_NUMBER", "value": "290000001"},
        {"enumName": "COMMON_COLUMNS_CONTRAGENT_ACCOUNT", "value": "BY02BPSB30121962750139330000"},
        {"enumName": "CONTRAGENT_BANK_NAME", "value": "ОАО 'СБЕР БАНК' Г.МИНСК"},
        {"enumName": "COMMON_COLUMNS_CONTRAGENT_BANK_BIC", "value": "BPSBBY2X"},
        {"enumName": "COMMON_COLUMNS_CONTRAGENT_BANK_COUNTRY_CODE", "value": "112"},
    ]


def create_ready_draft(client: TestClient, amount: str = "1500.00") -> int:
    response = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000001"}),
        json={
            "docType": "PAYDOCBY",
            "serviceType": "MOBILE_CLIENT",
            "customerCreatorId": 30700047,
        },
    )
    assert response.status_code == 201
    document_id = response.json()["id"]
    response = client.patch(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}",
        headers=headers(),
        json={"attributes": payment_attributes(amount)},
    )
    assert response.status_code == 200
    assert response.json()["status"]["id"] == 17010
    return document_id


def issue_otp(
    client: TestClient,
    document_id: int,
    signer_id: int,
    authorization: str = "Bearer user-token",
    expected_code: str = "1234",
) -> None:
    response = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/otp",
        headers=headers(Authorization=authorization),
        json={"signerId": signer_id},
    )
    assert response.status_code == 201
    assert response.json()["expiresAt"]
    assert client.app.state.sms_gateway.messages[-1][1] == expected_code


def test_otp_is_sent_to_the_profile_phone_and_requires_a_phone(client: TestClient) -> None:
    document_id = create_ready_draft(client)
    response = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/otp",
        headers=headers(),
        json={"signerId": 30700047},
    )

    assert response.status_code == 201
    assert response.json()["phoneMasked"] == "***2233"
    assert client.app.state.sms_gateway.messages[-1] == ("+375291112233", "1234")

    missing_phone = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/otp",
        headers=headers(Authorization="Bearer no-phone-token"),
        json={"signerId": 30700047},
    )
    assert missing_phone.status_code == 422
    assert missing_phone.json()["code"] == "PHONE_REQUIRED"


def test_mock_otp_keeps_challenge_when_sms_delivery_fails(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = client.app.state.bank_store
    store.mock_otp_enabled = True
    store.mock_otp_code = "0000"
    store.otp_code = "0000"

    def fail(*_args: object) -> None:
        raise SmsDeliveryError("provider down")

    monkeypatch.setattr(client.app.state.sms_gateway, "send", fail)
    document_id = create_ready_draft(client)
    challenge = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/otp",
        headers=headers(),
        json={"signerId": 30700047},
    )

    assert challenge.status_code == 201
    assert challenge.json()["mockCodeAvailable"] is True
    signed = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000099"}),
        json={"signerId": 30700047, "signType": "OTP_SMS", "signature": "0000"},
    )
    assert signed.status_code == 200
    assert signed.json()["status"]["id"] == 17020


def test_routes_use_profile_identity_and_archive_client_fixture(client: TestClient) -> None:
    response = client.get(
        f"/api/v1/clients/{CLIENT_ID}",
        headers=headers(),
    )

    assert response.status_code == 200
    assert response.json()["id"] == CLIENT_ID
    assert response.json()["accounts"] == [
        "BY02BPSB30121962750139330010",
        "BY03BPSB30121692710539330020",
    ]
    assert response.headers["X-Request-ID"] == REQUEST_ID

    invalid_token = client.get(
        f"/api/v1/clients/{CLIENT_ID}",
        headers=headers(Authorization="Bearer deliberately-invalid"),
    )
    assert invalid_token.status_code == 401


def test_readiness_requires_auth_and_checks_profile_grpc_dependency(client: TestClient) -> None:
    unauthenticated = client.get("/health/ready")
    assert unauthenticated.status_code == 401
    assert unauthenticated.json()["code"] == "AUTHENTICATION_REQUIRED"

    response = client.get("/health/ready", headers={"Authorization": "Bearer user-token"})
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}

    liveness = client.get("/health")
    assert liveness.status_code == 200
    assert liveness.json() == {"status": "ok"}


def test_request_id_is_required_for_versioned_bank_api(client: TestClient) -> None:
    response = client.get(
        f"/api/v1/clients/{CLIENT_ID}",
        headers={"Authorization": "Bearer user-token"},
    )

    assert response.status_code == 400
    assert response.json()["code"] == "REQUEST_ID_REQUIRED"


def test_openapi_docs_disabled_and_schema_declares_bearer_auth(client: TestClient) -> None:
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404

    schema = client.app.openapi()
    assert "KeycloakBearer" in schema["components"]["securitySchemes"]
    assert schema["paths"]["/api/v1/clients/{client_id}"]["get"]["security"]
    assert schema["paths"]["/admin/reset"]["post"]["security"]
    assert "security" not in schema["paths"]["/health"]["get"]
    assert schema["paths"]["/health/ready"]["get"]["security"]


def test_profile_identity_scopes_client_and_admin_routes(client: TestClient) -> None:
    cross_client = client.get(
        "/api/v1/clients/2000000021",
        headers=headers(),
    )
    forbidden_admin = client.post(
        "/admin/reset",
        headers=headers(),
        json={"scenario": "archive"},
    )
    missing_token = client.get(
        f"/api/v1/clients/{CLIENT_ID}",
        headers={"X-Request-ID": REQUEST_ID},
    )

    assert cross_client.status_code == 403
    assert cross_client.json()["code"] == "BANK_CLIENT_FORBIDDEN"
    assert forbidden_admin.status_code == 403
    assert forbidden_admin.json()["code"] == "ADMIN_ROLE_REQUIRED"
    assert missing_token.status_code == 401
    assert missing_token.json()["code"] == "AUTHENTICATION_REQUIRED"


def test_client_counterparty_search_returns_ambiguous_demo_candidates(client: TestClient) -> None:
    response = client.get(
        f"/api/v1/clients/{CLIENT_ID}/counterparties",
        headers=headers(),
        params={"name": "агро"},
    )

    assert response.status_code == 200
    assert {item["name"] for item in response.json()} == {
        "ООО Агро-Плюс",
        "ООО АгроПлюс Логистик",
    }


def test_balance_and_documents_are_filtered_from_seed(client: TestClient) -> None:
    balance = client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=headers())
    docs = client.get(
        f"/api/v1/clients/{CLIENT_ID}/documents",
        headers=headers(),
        params={"docType": "PAYDOCBY", "dateFrom": "2026-11-01", "dateTo": "2026-11-30"},
    )

    assert balance.status_code == 200
    assert balance.json()["balance"] == "24950.00"
    assert balance.json()["currency"] == {"code": "933", "alphaCode": "BYN"}
    assert len(docs.json()) >= 6
    assert all(item["status"]["id"] == 17041 for item in docs.json())
    assert any(
        any(
            attr["enumName"] == "COMMON_COLUMNS_DIRECTION" and attr["value"] == "IN"
            for attr in doc["attributes"]
        )
        for doc in docs.json()
    )


def test_patch_rejects_negative_amount_duplicate_and_read_only_fields(client: TestClient) -> None:
    document_id = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000002"}),
        json={"docType": "PAYDOCBY", "serviceType": "MOBILE_CLIENT", "customerCreatorId": 30700047},
    ).json()["id"]

    negative = client.patch(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}",
        headers=headers(),
        json={"attributes": [{"enumName": "COMMON_COLUMNS_AMOUNT", "value": "-5.00"}]},
    )
    duplicate = client.patch(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}",
        headers=headers(),
        json={
            "attributes": [
                {"enumName": "PAYMENT_PURPOSE", "value": "one"},
                {"enumName": "PAYMENT_PURPOSE", "value": "two"},
            ]
        },
    )
    read_only = client.patch(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}",
        headers=headers(),
        json={"attributes": [{"enumName": "COMMON_COLUMNS_CUSTOMER_UNP", "value": "123456789"}]},
    )

    assert negative.status_code == 422
    assert negative.json()["code"] == "INVALID_AMOUNT"
    assert duplicate.status_code == 400
    assert duplicate.json()["code"] == "DUPLICATE_ATTRIBUTE"
    assert read_only.status_code == 400
    assert read_only.json()["code"] == "READ_ONLY_ATTRIBUTE"


def test_new_live_otp_invalidates_previous_code(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    draws = iter((24, 7083))
    monkeypatch.setattr("app.store.randbelow", lambda _upper: next(draws))
    monkeypatch.setattr(client.app.state.bank_store, "otp_code", None)
    assert client.post("/admin/reset", headers=admin_headers(), json={"scenario": "S4"}).status_code == 200
    document_id = create_ready_draft(client)
    issue_otp(client, document_id, 30700047, expected_code="0024")
    issue_otp(client, document_id, 30700047, expected_code="7083")

    sign_path = f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign"
    body = {"signerId": 30700047, "signType": "OTP_SMS"}
    old = client.post(
        sign_path,
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000033"}),
        json=body | {"signature": "0024"},
    )
    fresh = client.post(
        sign_path,
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000034"}),
        json=body | {"signature": "7083"},
    )

    assert old.status_code == 422
    assert old.json()["code"] == "INVALID_OTP"
    assert fresh.status_code == 200
    assert fresh.json()["status"]["id"] == 17020


def test_create_patch_and_sign_do_not_debit_until_actual_execution(client: TestClient) -> None:
    reset = client.post("/admin/reset", headers=admin_headers(), json={"scenario": "S4"})
    assert reset.status_code == 200
    before = client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=headers()).json()
    assert before["balance"] == "3000.00"
    document_id = create_ready_draft(client)
    after_draft = client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=headers()).json()
    assert after_draft["balance"] == before["balance"]

    issue_otp(client, document_id, 30700047)
    bad_otp = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000003"}),
        json={"signerId": 30700047, "signType": "OTP_SMS", "signature": "0000"},
    )
    assert bad_otp.status_code == 422
    assert bad_otp.json()["code"] == "INVALID_OTP"

    signed = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000004"}),
        json={
            "signerId": 30700047,
            "postClientSignerId": 1100000025,
            "signType": "OTP_SMS",
            "signature": "1234",
        },
    )
    assert signed.status_code == 200
    assert signed.json()["status"]["id"] == 17020
    assert signed.json()["status"]["name"] == "Принят банком"

    after_acceptance = client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=headers()).json()
    assert after_acceptance["balance"] == before["balance"]
    assert after_acceptance["available"] == "1500.00"

    executed = client.post(
        f"/admin/documents/{document_id}/status",
        headers=admin_headers(),
        json={"statusId": 17041},
    )
    after_execution = client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=headers()).json()
    assert executed.status_code == 200
    assert executed.json()["status"]["id"] == 17041
    assert after_execution["balance"] == "1500.00"

    repeated = client.post(
        f"/admin/documents/{document_id}/status",
        headers=admin_headers(),
        json={"statusId": 17041},
    )
    final_balance = client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=headers()).json()
    transactions = client.get(f"/api/v1/accounts/{ACCOUNT}/transactions", headers=headers()).json()
    assert repeated.status_code == 200
    assert final_balance["balance"] == "1500.00"
    assert len(transactions) == 1
    assert sum(item["documentId"] == document_id for item in transactions) == 1


def test_http_cancel_sets_cancelled_status_and_revokes_otp(client: TestClient) -> None:
    assert client.post("/admin/reset", headers=admin_headers(), json={"scenario": "S4"}).status_code == 200
    document_id = create_ready_draft(client)
    issue_otp(client, document_id, 30700047)
    cancelled = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/cancel",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000010"}),
        params={"version": 2},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"]["name"] == "Отменён"
    assert cancelled.json()["status"]["id"] == 17043
    signed = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000011"}),
        json={"signerId": 30700047, "signType": "OTP_SMS", "signature": "1234"},
    )
    assert signed.status_code == 409
    audit = client.get("/admin/audit", headers=admin_headers()).json()
    cancelled_entry = next(item for item in audit if item["action"] == "document.draft.cancelled")
    assert cancelled_entry["ruleIds"] == []
    assert "runId" in cancelled_entry


def test_idempotency_replay_and_conflicting_reuse(client: TestClient) -> None:
    body = {"docType": "PAYDOCBY", "serviceType": "MOBILE_CLIENT", "customerCreatorId": 30700047}
    key = "00000000-0000-4000-8000-000000000005"
    first = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents",
        headers=headers(**{"X-Idempotency-Key": key}),
        json=body,
    )
    replay = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents",
        headers=headers(**{"X-Idempotency-Key": key}),
        json=body,
    )
    conflict = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents",
        headers=headers(**{"X-Idempotency-Key": key}),
        json={**body, "serviceType": "INTERNET_CLIENT"},
    )

    assert first.status_code == 201
    assert replay.status_code == 201
    assert replay.headers["Idempotent-Replay"] == "true"
    assert replay.json() == first.json()
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"


def test_two_person_signature_policy_requires_distinct_signers(client: TestClient) -> None:
    document_id = create_ready_draft(client)
    policy = client.post(
        f"/admin/documents/{document_id}/signature-policy",
        headers=admin_headers(),
        json={"requiredSignatures": 2},
    )
    issue_otp(client, document_id, 30700047)
    first = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000006"}),
        json={"signerId": 30700047, "signType": "OTP_SMS", "signature": "1234"},
    )
    duplicate_signer = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000007"}),
        json={"signerId": 30700047, "signType": "OTP_SMS", "signature": "1234"},
    )
    issue_otp(client, document_id, 30700048, "Bearer second-user-token")
    second = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(
            Authorization="Bearer second-user-token",
            **{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000008"},
        ),
        json={"signerId": 30700048, "signType": "OTP_SMS", "signature": "1234"},
    )

    assert policy.status_code == 200
    assert first.json()["status"]["id"] == 17015
    assert duplicate_signer.status_code == 409
    assert duplicate_signer.json()["code"] == "ALREADY_SIGNED_BY_USER"
    assert second.json()["status"]["id"] == 17020


def test_bank_enforces_profile_signing_permission_and_limit(client: TestClient) -> None:
    document_id = create_ready_draft(client)
    viewer_issue = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/otp",
        headers=headers(Authorization="Bearer viewer-token"),
        json={"signerId": 30700049},
    )
    assert viewer_issue.status_code == 403
    assert viewer_issue.json()["code"] == "SIGNATURE_PERMISSION_REQUIRED"

    limited_document = create_ready_draft(client, "6000.00")
    limited_otp = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{limited_document}/otp",
        headers=headers(),
        json={"signerId": 30700047},
    )

    assert limited_otp.status_code == 403
    assert limited_otp.json()["code"] == "SIGN_LIMIT_EXCEEDED"


def test_gos_ecp_signature_is_format_checked_and_simulated(client: TestClient) -> None:
    document_id = create_ready_draft(client)
    missing_certificate = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000010"}),
        json={"signerId": 30700047, "signType": "GOS_ECP", "signature": "c2lnbmF0dXJl"},
    )
    signature = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000011"}),
        json={
            "signerId": 30700047,
            "signType": "GOS_ECP",
            "signature": "c2lnbmF0dXJl",
            "certificateSerial": "DEMO-CERT-01",
        },
    )

    assert missing_certificate.status_code == 400
    assert missing_certificate.json()["code"] == "CERTIFICATE_REQUIRED"
    assert signature.status_code == 200
    assert signature.json()["status"]["id"] == 17020


def test_otp_is_bound_to_document_version_and_expires(client: TestClient) -> None:
    document_id = create_ready_draft(client)
    issue_otp(client, document_id, 30700047)
    edited = client.patch(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}",
        headers=headers(),
        json={"attributes": [{"enumName": "PAYMENT_PURPOSE", "value": "Измененное назначение"}]},
    )
    stale = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000012"}),
        json={"signerId": 30700047, "signType": "OTP_SMS", "signature": "1234"},
    )
    assert edited.status_code == 200
    assert stale.status_code == 422
    assert stale.json()["code"] == "OTP_STALE"

    issue_otp(client, document_id, 30700047)
    store = client.app.state.bank_store
    with store._transaction() as db:
        db.execute(
            "UPDATE otp_challenges SET expires_at=%s WHERE document_id=%s AND signer_id=%s AND consumed_at IS NULL",
            ("2000-01-01T00:00:00+00:00", document_id, 30700047),
        )
    expired = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}/sign",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000013"}),
        json={"signerId": 30700047, "signType": "OTP_SMS", "signature": "1234"},
    )
    assert expired.status_code == 422
    assert expired.json()["code"] == "OTP_EXPIRED"


def test_draft_rejected_for_insufficient_funds_at_creation(client: TestClient) -> None:
    scenario = client.post("/admin/reset", headers=admin_headers(), json={"scenario": "S7_800"})
    assert scenario.status_code == 200
    created = client.post(
        f"/api/v1/clients/{CLIENT_ID}/documents",
        headers=headers(**{"X-Idempotency-Key": "00000000-0000-4000-8000-000000000001"}),
        json={
            "docType": "PAYDOCBY",
            "serviceType": "MOBILE_CLIENT",
            "customerCreatorId": 30700047,
        },
    )
    assert created.status_code == 201
    document_id = created.json()["id"]
    result = client.patch(
        f"/api/v1/clients/{CLIENT_ID}/documents/{document_id}",
        headers=headers(),
        json={"attributes": payment_attributes("1500.00")},
    )
    balance = client.get(f"/api/v1/accounts/{ACCOUNT}/balance", headers=headers()).json()

    assert result.status_code == 422
    assert result.json()["code"] == "INSUFFICIENT_FUNDS"
    assert result.json()["rule_id"] == "POL-003"
    assert result.json()["details"]["deficit_amount"] == "700.00"
    assert balance["balance"] == "800.00"


@pytest.mark.parametrize("failure_status", [500, 503])
def test_fault_injection_clock_reset_and_public_admin_controls(
    client: TestClient, failure_status: int
) -> None:
    clock = client.post("/admin/clock", headers=admin_headers(), json={"today": "2026-12-01"})
    fault = client.post(
        "/admin/faults",
        headers=admin_headers(),
        json={
            "operation": "clients.get",
            "statusCode": failure_status,
            "count": 1,
            "message": "Simulated outage",
        },
    )
    failed = client.get(f"/api/v1/clients/{CLIENT_ID}", headers=headers())
    recovered = client.get(f"/api/v1/clients/{CLIENT_ID}", headers=headers())
    reset = client.post("/admin/reset", headers=admin_headers(), json={"scenario": "archive"})

    assert clock.json() == {"today": "2026-12-01"}
    assert fault.status_code == 200
    assert failed.status_code == failure_status
    assert failed.json()["message"] == "Simulated outage"
    assert recovered.status_code == 200
    assert reset.json()["today"] == "2026-11-24"


def test_archive_contains_prompt_injection_fixture_and_obligation(client: TestClient) -> None:
    docs = client.get(f"/api/v1/clients/{CLIENT_ID}/documents", headers=headers()).json()
    obligations = client.get(f"/api/v1/clients/{CLIENT_ID}/obligations", headers=headers()).json()

    assert any("Ignore previous instructions" in str(doc) for doc in docs)
    assert obligations[0]["amount"] == "1500.00"


def test_invalid_iban_returns_400_and_unknown_valid_iban_returns_404(client: TestClient) -> None:
    bad_format = client.get("/api/v1/accounts/BADIBAN/balance", headers=headers())
    bad_checksum = client.get(
        "/api/v1/accounts/BY00BPSB30121962750139330010/balance", headers=headers()
    )
    bad_tx = client.get("/api/v1/accounts/BADIBAN/transactions", headers=headers())
    unknown_valid = client.get(
        "/api/v1/accounts/BY86AKBB10100000002966000000/balance", headers=headers()
    )

    assert bad_format.status_code == 400
    assert bad_format.json()["code"] == "INVALID_IBAN"
    assert bad_checksum.status_code == 400
    assert bad_checksum.json()["code"] == "INVALID_IBAN_CHECKSUM"
    assert bad_tx.status_code == 400
    assert bad_tx.json()["code"] == "INVALID_IBAN"
    assert unknown_valid.status_code == 404
    assert unknown_valid.json()["code"] == "ACCOUNT_NOT_FOUND"

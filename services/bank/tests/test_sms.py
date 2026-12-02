from __future__ import annotations

import base64
import json
from urllib.error import URLError

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.sms import (
    LoggingSmsGateway,
    SmsDeliveryError,
    SmsGateGateway,
    WebhookSmsGateway,
    build_sms_gateway,
    mask_phone,
    sms_message,
)


class _Response:
    status = 204

    def read(self, _limit: int) -> bytes:
        return b'{"id":"test-receipt"}'

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def test_sms_message_contains_the_code_and_does_not_expose_it_in_the_phone_mask() -> None:
    assert "1234" in sms_message("1234")
    assert mask_phone("+375 (29) 111-22-33") == "***2233"


def test_logging_gateway_does_not_log_the_code(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        LoggingSmsGateway().send("+375291112233", "1234")

    assert "1234" not in caplog.text
    assert "***2233" in caplog.text


def test_webhook_gateway_posts_phone_and_message(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return _Response()

    monkeypatch.setattr("app.sms.urlopen", fake_urlopen)

    WebhookSmsGateway("https://sms.example.test/send", "secret-token", 2.5).send(
        "+375291112233", "1234"
    )

    assert captured["url"] == "https://sms.example.test/send"
    assert captured["timeout"] == 2.5
    assert captured["headers"]["Authorization"] == "Bearer secret-token"
    assert captured["payload"]["to"] == "+375291112233"
    assert "1234" in captured["payload"]["message"]


def test_webhook_gateway_reports_delivery_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(*_args, **_kwargs):
        raise URLError("provider down")

    monkeypatch.setattr("app.sms.urlopen", fake_urlopen)

    with pytest.raises(SmsDeliveryError):
        WebhookSmsGateway("https://sms.example.test/send").send("+375291112233", "1234")


def test_smsgate_gateway_posts_basic_auth_and_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(request.data.decode("utf-8"))
        return _Response()

    monkeypatch.setattr("app.sms.urlopen", fake_urlopen)

    receipt = SmsGateGateway(
        "gateway-user", "gateway-pass", timeout_seconds=7.5, device_id="test-device"
    ).send("+375295576128", "1234")

    expected_auth = base64.b64encode(b"gateway-user:gateway-pass").decode("ascii")
    assert captured["url"] == SmsGateGateway.DEFAULT_URL
    assert captured["timeout"] == 7.5
    assert captured["headers"]["Authorization"] == f"Basic {expected_auth}"
    assert captured["headers"]["User-agent"] == "BBAgent-SMS/1.0"
    assert captured["payload"]["phoneNumbers"] == ["+375295576128"]
    assert "1234" in captured["payload"]["textMessage"]["text"]
    assert captured["payload"]["deviceId"] == "test-device"
    assert receipt == "test-receipt"


def test_smsgate_gateway_reports_delivery_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(*_args, **_kwargs):
        raise URLError("gateway down")

    monkeypatch.setattr("app.sms.urlopen", fake_urlopen)

    with pytest.raises(SmsDeliveryError):
        SmsGateGateway("gateway-user", "gateway-pass").send("+375295576128", "1234")


def test_smsgate_encrypts_message_and_phone_for_the_configured_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    monkeypatch.setenv("BANK_SMS_WEBHOOK_URL", "")
    monkeypatch.setenv("SMSGATE_USERNAME", "gateway-user")
    monkeypatch.setenv("SMSGATE_PASSWORD", "gateway-pass")
    monkeypatch.setenv("SMSGATE_DEVICE_ID", "test-device")
    monkeypatch.setenv("SMSGATE_DEVICE_PUBLIC_KEY", base64.b64encode(public_key).decode())
    monkeypatch.setenv("SMSGATE_DEVICE_KEY_VERSION", "3")
    captured = {}

    def fake_urlopen(request, timeout):
        captured.update(json.loads(request.data))
        return _Response()

    def decrypt(value: str) -> tuple[bytes, str]:
        prefix, algorithm, version, key_version, wrapped_key, iv, ciphertext = value.split("$")
        assert (prefix, algorithm, version, key_version) == ("", "rsa-oaep-aes-256-gcm", "v=1", "k=3")
        key = private_key.decrypt(
            base64.b64decode(wrapped_key),
            padding.OAEP(mgf=padding.MGF1(hashes.SHA1()), algorithm=hashes.SHA256(), label=None),
        )
        nonce = base64.b64decode(iv)
        return nonce, AESGCM(key).decrypt(nonce, base64.b64decode(ciphertext), None).decode()

    monkeypatch.setattr("app.sms.urlopen", fake_urlopen)
    build_sms_gateway().send("+375291112233", "987654")

    assert captured["deviceId"] == "test-device"
    assert captured["isEncrypted"] is True
    phone_iv, phone = decrypt(captured["phoneNumbers"][0])
    text_iv, text = decrypt(captured["textMessage"]["text"])
    assert len(phone_iv) == len(text_iv) == 12
    assert phone_iv != text_iv
    assert phone == "+375291112233"
    assert "987654" in text


def test_build_sms_gateway_prefers_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BANK_SMS_WEBHOOK_URL", "https://sms.example.test/send")
    monkeypatch.setenv("SMSGATE_USERNAME", "gateway-user")
    monkeypatch.setenv("SMSGATE_PASSWORD", "gateway-pass")

    assert isinstance(build_sms_gateway(), WebhookSmsGateway)


def test_build_sms_gateway_uses_smsgate_when_webhook_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BANK_SMS_WEBHOOK_URL", raising=False)
    monkeypatch.setenv("SMSGATE_USERNAME", "gateway-user")
    monkeypatch.setenv("SMSGATE_PASSWORD", "gateway-pass")
    monkeypatch.setenv("SMSGATE_DEVICE_ID", " test-device ")
    monkeypatch.setenv("SMSGATE_URL", " ")

    gateway = build_sms_gateway()
    assert isinstance(gateway, SmsGateGateway)
    assert gateway.device_id == "test-device"
    assert gateway.url == SmsGateGateway.DEFAULT_URL


def test_build_sms_gateway_falls_back_to_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BANK_SMS_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SMSGATE_USERNAME", raising=False)
    monkeypatch.delenv("SMSGATE_PASSWORD", raising=False)
    monkeypatch.delenv("BANK_SMS_REQUIRED", raising=False)

    assert isinstance(build_sms_gateway(), LoggingSmsGateway)


def test_build_sms_gateway_fails_when_provider_is_required_but_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BANK_SMS_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SMSGATE_USERNAME", raising=False)
    monkeypatch.delenv("SMSGATE_PASSWORD", raising=False)
    monkeypatch.delenv("BANK_ALLOW_MOCK_OTP", raising=False)
    monkeypatch.setenv("BANK_SMS_REQUIRED", "true")

    with pytest.raises(RuntimeError, match="BANK_SMS_REQUIRED"):
        build_sms_gateway()


def test_build_sms_gateway_allows_logging_when_mock_otp_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("BANK_SMS_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("SMSGATE_USERNAME", raising=False)
    monkeypatch.delenv("SMSGATE_PASSWORD", raising=False)
    monkeypatch.setenv("BANK_SMS_REQUIRED", "true")
    monkeypatch.setenv("BANK_ALLOW_MOCK_OTP", "true")

    assert isinstance(build_sms_gateway(), LoggingSmsGateway)

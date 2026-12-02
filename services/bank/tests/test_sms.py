from __future__ import annotations

import base64
import json
from urllib.error import URLError

import pytest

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

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def test_sms_message_contains_the_code_and_does_not_expose_it_in_the_phone_mask() -> None:
    assert "123456" in sms_message("123456")
    assert mask_phone("+375 (29) 111-22-33") == "***2233"


def test_logging_gateway_does_not_log_the_code(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        LoggingSmsGateway().send("+375291112233", "123456")

    assert "123456" not in caplog.text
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
        "+375291112233", "123456"
    )

    assert captured["url"] == "https://sms.example.test/send"
    assert captured["timeout"] == 2.5
    assert captured["headers"]["Authorization"] == "Bearer secret-token"
    assert captured["payload"]["to"] == "+375291112233"
    assert "123456" in captured["payload"]["message"]


def test_webhook_gateway_reports_delivery_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(*_args, **_kwargs):
        raise URLError("provider down")

    monkeypatch.setattr("app.sms.urlopen", fake_urlopen)

    with pytest.raises(SmsDeliveryError):
        WebhookSmsGateway("https://sms.example.test/send").send("+375291112233", "123456")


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

    SmsGateGateway("gateway-user", "gateway-pass", timeout_seconds=7.5).send(
        "+375295576128", "123456"
    )

    expected_auth = base64.b64encode(b"gateway-user:gateway-pass").decode("ascii")
    assert captured["url"] == SmsGateGateway.DEFAULT_URL
    assert captured["timeout"] == 7.5
    assert captured["headers"]["Authorization"] == f"Basic {expected_auth}"
    assert captured["payload"]["phoneNumbers"] == ["+375295576128"]
    assert "123456" in captured["payload"]["textMessage"]["text"]


def test_smsgate_gateway_reports_delivery_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(*_args, **_kwargs):
        raise URLError("gateway down")

    monkeypatch.setattr("app.sms.urlopen", fake_urlopen)

    with pytest.raises(SmsDeliveryError):
        SmsGateGateway("gateway-user", "gateway-pass").send("+375295576128", "123456")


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

    assert isinstance(build_sms_gateway(), SmsGateGateway)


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
    monkeypatch.setenv("BANK_SMS_REQUIRED", "true")

    with pytest.raises(RuntimeError, match="BANK_SMS_REQUIRED"):
        build_sms_gateway()

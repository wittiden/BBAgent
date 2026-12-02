from __future__ import annotations

import base64
import json
import logging
import os
import re
from http.client import HTTPException
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger("mock_bank.sms")


class SmsDeliveryError(RuntimeError):
    """Raised when the configured SMS provider rejects or cannot receive a message."""


class SmsGateway(Protocol):
    def send(self, phone: str, code: str) -> str | None: ...


def mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    return f"***{digits[-4:]}" if digits else "***"


def sms_message(code: str) -> str:
    return (
        f"BBAgent: код подтверждения платежа {code}. "
        "Никому не сообщайте код. Срок действия 5 минут."
    )


class LoggingSmsGateway:
    """Local development gateway: records delivery without exposing the OTP in logs."""

    def send(self, phone: str, code: str) -> None:
        del code
        logger.info("SMS OTP sent to %s", mask_phone(phone))


class WebhookSmsGateway:
    """Generic SMS provider adapter: POST {to, message} to a configured webhook."""

    def __init__(self, url: str, token: str = "", timeout_seconds: float = 5.0) -> None:
        self.url = url
        self.token = token
        self.timeout_seconds = timeout_seconds

    def send(self, phone: str, code: str) -> None:
        payload = json.dumps(
            {"to": phone, "message": sms_message(code)},
            ensure_ascii=False,
        ).encode("utf-8")
        request = Request(self.url, data=payload, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
        if self.token:
            request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                if response.status < 200 or response.status >= 300:
                    raise SmsDeliveryError(f"SMS provider returned HTTP {response.status}")
        except (HTTPError, URLError, OSError, ValueError) as exc:
            logger.warning("SMS delivery failed for %s: %s", mask_phone(phone), type(exc).__name__)
            raise SmsDeliveryError("SMS provider is unavailable") from exc


def _encrypt_smsgate(value: str, public_key: rsa.RSAPublicKey, version: int) -> str:
    aes_key = AESGCM.generate_key(bit_length=256)
    nonce = os.urandom(12)
    wrapped_key = public_key.encrypt(
        aes_key,
        padding.OAEP(mgf=padding.MGF1(hashes.SHA1()), algorithm=hashes.SHA256(), label=None),
    )
    ciphertext = AESGCM(aes_key).encrypt(nonce, value.encode("utf-8"), None)
    chunks = [base64.b64encode(part).decode("ascii") for part in (wrapped_key, nonce, ciphertext)]
    return "$".join(("", "rsa-oaep-aes-256-gcm", "v=1", f"k={version}", *chunks))


class SmsGateGateway:
    """SMSGate adapter: sends through an Android phone with a SIM card."""

    DEFAULT_URL = "https://api.sms-gate.app/3rdparty/v1/messages"

    def __init__(
        self,
        username: str,
        password: str,
        url: str = DEFAULT_URL,
        timeout_seconds: float = 10.0,
        device_id: str = "",
        device_key: tuple[rsa.RSAPublicKey, int] | None = None,
    ) -> None:
        self.url = url
        self.username = username
        self.password = password
        self.timeout_seconds = timeout_seconds
        self.device_id = device_id
        self.device_key = device_key

    def send(self, phone: str, code: str) -> str | None:
        text = sms_message(code)
        if self.device_key:
            text = _encrypt_smsgate(text, *self.device_key)
            phone_number = _encrypt_smsgate(phone, *self.device_key)
        else:
            phone_number = phone
        message = {"textMessage": {"text": text}, "phoneNumbers": [phone_number]}
        if self.device_id:
            message["deviceId"] = self.device_id
        if self.device_key:
            message["isEncrypted"] = True
        payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
        credentials = base64.b64encode(
            f"{self.username}:{self.password}".encode("utf-8")
        ).decode("ascii")
        request = Request(
            self.url,
            data=payload,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "BBAgent-SMS/1.0",
            },
            method="POST",
        )
        request.add_unredirected_header("Authorization", f"Basic {credentials}")
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                if response.status < 200 or response.status >= 300:
                    raise SmsDeliveryError(f"SMSGate returned HTTP {response.status}")
                try:
                    result = json.loads(response.read(65536))
                except (HTTPException, OSError, ValueError):
                    logger.warning("SMSGate accepted the request without a readable receipt")
                    return None
                message_id = result.get("id") if isinstance(result, dict) else None
                return message_id if isinstance(message_id, str) else None
        except (HTTPError, URLError, OSError, ValueError) as exc:
            logger.warning(
                "SMSGate delivery failed for %s: %s",
                mask_phone(phone),
                type(exc).__name__,
            )
            raise SmsDeliveryError("SMS provider is unavailable") from exc


def _sms_timeout(default: float) -> float:
    try:
        return max(0.1, float(os.getenv("BANK_SMS_TIMEOUT_SECONDS", str(default))))
    except ValueError:
        return default


def _sms_required() -> bool:
    return os.getenv("BANK_SMS_REQUIRED", "").strip().lower() in {"1", "true", "yes", "on"}


def _mock_otp_enabled() -> bool:
    return os.getenv("BANK_ALLOW_MOCK_OTP", "").strip().lower() in {"1", "true", "yes", "on"}


def _smsgate_device_key(device_id: str) -> tuple[rsa.RSAPublicKey, int] | None:
    public_key = os.getenv("SMSGATE_DEVICE_PUBLIC_KEY", "").strip()
    key_version = os.getenv("SMSGATE_DEVICE_KEY_VERSION", "").strip()
    if not public_key and not key_version:
        return None
    try:
        key = serialization.load_der_public_key(base64.b64decode(public_key, validate=True))
        version = int(key_version)
    except ValueError as exc:
        raise RuntimeError("Invalid SMSGate device public key or version") from exc
    if not device_id or not isinstance(key, rsa.RSAPublicKey) or key.key_size != 2048 or version < 1:
        raise RuntimeError("SMSGate encryption requires a device ID, RSA-2048 key and positive version")
    return key, version


def build_sms_gateway() -> SmsGateway:
    url = os.getenv("BANK_SMS_WEBHOOK_URL", "").strip()
    if url:
        token = os.getenv("BANK_SMS_WEBHOOK_TOKEN", "").strip()
        logger.info("SMS provider configured: webhook")
        return WebhookSmsGateway(url, token, _sms_timeout(5.0))

    username = os.getenv("SMSGATE_USERNAME", "").strip()
    password = os.getenv("SMSGATE_PASSWORD", "").strip()
    if username and password:
        gateway_url = os.getenv("SMSGATE_URL", "").strip() or SmsGateGateway.DEFAULT_URL
        device_id = os.getenv("SMSGATE_DEVICE_ID", "").strip()
        logger.info("SMS provider configured: SMSGate")
        return SmsGateGateway(
            username, password, gateway_url, _sms_timeout(10.0), device_id,
            _smsgate_device_key(device_id),
        )

    if _sms_required() and not _mock_otp_enabled():
        raise RuntimeError(
            "BANK_SMS_REQUIRED is set, but no SMS provider is configured. "
            "Set BANK_SMS_WEBHOOK_URL or SMSGATE_USERNAME/SMSGATE_PASSWORD."
        )

    if _mock_otp_enabled():
        logger.warning(
            "SMS provider is not configured; using the logging gateway because "
            "the demo mock OTP fallback is enabled"
        )
    else:
        logger.warning("SMS provider is not configured; using the logging gateway")
    return LoggingSmsGateway()

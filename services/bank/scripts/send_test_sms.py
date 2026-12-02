"""Send one SMS through the configured provider (webhook or SMSGate)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sms import SmsDeliveryError, build_sms_gateway  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phone", help="E.164 phone number, for example +375295576128")
    parser.add_argument(
        "--code",
        default=os.getenv("BANK_OTP_CODE", "1234"),
        help="four-digit demo code (defaults to BANK_OTP_CODE)",
    )
    args = parser.parse_args()

    try:
        gateway = build_sms_gateway()
    except RuntimeError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    print(f"gateway={type(gateway).__name__}")
    try:
        message_id = gateway.send(args.phone, args.code)
    except SmsDeliveryError as exc:
        print(f"delivery failed: {exc}", file=sys.stderr)
        return 1

    print("SMS request accepted by the provider")
    if message_id:
        print(f"message_id={message_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Send one SMS through the configured provider (webhook or SMSGate)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.sms import SmsDeliveryError, build_sms_gateway  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phone", help="E.164 phone number, for example +375295576128")
    parser.add_argument("--code", default="123456", help="six-digit demo code")
    args = parser.parse_args()

    gateway = build_sms_gateway()
    print(f"gateway={type(gateway).__name__}")
    try:
        gateway.send(args.phone, args.code)
    except SmsDeliveryError as exc:
        print(f"delivery failed: {exc}", file=sys.stderr)
        return 1

    print("SMS request accepted by the provider")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

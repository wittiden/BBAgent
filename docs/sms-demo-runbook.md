# Real-SMS demo runbook

This flow sends a real SMS to the demo signer. With `BANK_SMS_REQUIRED=true`,
the bank generates a six-digit OTP for each challenge. A new challenge revokes
the previous one for the same signer and document.

## Demo account

The `accountant` seed account is the signer used by the acceptance harness:

- username: `accountant`
- password: `bbagent-demo-123` (or `KC_BOOTSTRAP_USER_PASSWORD` from `.env`)
- phone: `KC_BOOTSTRAP_ACCOUNTANT_PHONE` from `.env` (set to `+375295576128` for this demo)
- bank client: `2000000020`
- sign limit: `5000.00 BYN`

Keycloak bootstrap applies the configured phone to the demo signer.

## 1. Configure the provider

Copy `.env.example` to `.env` and choose **one** provider. In this workspace
`.env` is already created with `BANK_SMS_REQUIRED=true`; fill the provider
credentials below.

### SMSGate (Android phone with the SIM card)

```env
BANK_SMS_WEBHOOK_URL=
BANK_SMS_WEBHOOK_TOKEN=
SMSGATE_USERNAME=<username from the SMSGate app>
SMSGATE_PASSWORD=<password from the SMSGate app>
SMSGATE_URL=https://api.sms-gate.app/3rdparty/v1/messages
BANK_SMS_REQUIRED=true
BANK_ALLOW_MOCK_OTP=true
BANK_OTP_MOCK_CODE=0000
BANK_OTP_CODE=1234
KC_BOOTSTRAP_ACCOUNTANT_PHONE=<demo signer's number in E.164 format>
BBAGENT_OTP_SMS_TIMEOUT=20
BBAGENT_SHOW_MOCK_OTP=true
```

The SMSGate app must be running, connected to the cloud, and the SIM card must
be able to send SMS. If device-paired encryption is enabled, set
`SMSGATE_DEVICE_ID`, `SMSGATE_DEVICE_PUBLIC_KEY` and `SMSGATE_DEVICE_KEY_VERSION`
using the device listing. Verify the key fingerprint displayed on the phone
before use or after rotation. Follow the [SMSGate encryption guide](https://docs.sms-gate.app/privacy/encryption/).

### Generic webhook

```env
SMSGATE_USERNAME=
SMSGATE_PASSWORD=
BANK_SMS_WEBHOOK_URL=https://your-provider.example/send
BANK_SMS_WEBHOOK_TOKEN=<bearer token>
BANK_SMS_REQUIRED=true
BANK_ALLOW_MOCK_OTP=true
BANK_OTP_MOCK_CODE=0000
BANK_OTP_CODE=1234
KC_BOOTSTRAP_ACCOUNTANT_PHONE=<demo signer's number in E.164 format>
BBAGENT_OTP_SMS_TIMEOUT=20
BBAGENT_SHOW_MOCK_OTP=true
```

The webhook receives the recipient in `to` and the OTP text in `message`.
Use an HTTPS URL.

The real-SMS overlay also enables the demo fallback:
`BANK_ALLOW_MOCK_OTP=true`, `BANK_OTP_MOCK_CODE=0000` and
`BBAGENT_SHOW_MOCK_OTP=true`. If the provider is unavailable, the bank keeps
the challenge and the code `0000` remains usable. This is demo-only; production
sets both flags to false.

## 2. Start the stack with the real-SMS overlay

```powershell
docker compose -f docker-compose.yml -f docker-compose.sms-demo.yml `
  --env-file .env up -d --build --wait --wait-timeout 600
```

The overlay:

- refuses to start the bank if no provider is configured
  (`BANK_SMS_REQUIRED=true`);
- hides `demo_code` in the UI (`BBAGENT_SYNTHETIC_OTP_CODE=""`);
- gives the BFF up to 20 seconds to wait for the bank/SMS provider.

## 3. Update the phone on an existing stack

On a fresh stack the seed phone is applied automatically. If the Keycloak realm
already exists, re-run the bootstrap after pulling the change:

```powershell
docker compose -f docker-compose.yml -f docker-compose.sms-demo.yml `
  --env-file .env run --rm keycloak_bootstrap
```

The bootstrap updates the existing `accountant` user's phone attribute.

## 4. Verify SMS delivery

Send a test SMS from inside the bank container:

```powershell
docker compose -f docker-compose.yml -f docker-compose.sms-demo.yml --env-file .env `
  exec bank python scripts/send_test_sms.py <test-recipient> --code 1234
```

Expected output:

```text
gateway=SmsGateGateway
SMS request accepted by the provider
```

SMSGate also returns a message ID. Use the provider's status endpoint to verify
delivery. The test script sends a sample message without creating a payment
challenge.

If it prints `gateway=LoggingSmsGateway`, the provider variables are missing;
the bank should not start in that case when `BANK_SMS_REQUIRED=true`.

## 5. Confirm a payment

1. Open <http://127.0.0.1:8000> and sign in as `accountant`.
2. Open **Профиль** in the top-right corner: it shows the signer's name,
   login, phone `+375295576128` and the demo password (the overlay enables
   `BBAGENT_SHOW_DEMO_CREDENTIALS=true`).
3. Create or open a payment draft (the standard demo amount is
   `1 500 BYN`, which is within the accountant's `5 000 BYN` limit).
4. Click **Получить SMS-код**.
5. Read the code from the SMS on `+375295576128` and enter it. If SMS delivery
   failed, enter the demo mock code `0000` (shown in the card when
   `BBAGENT_SHOW_MOCK_OTP=true`).
6. Confirm the payment.

The card shows the remaining validity time of the code. The UI shows only the
masked phone in real-SMS mode.

## Troubleshooting

- **Bank exits at startup with `BANK_SMS_REQUIRED`**: neither
  `BANK_SMS_WEBHOOK_URL` nor `SMSGATE_USERNAME`/`SMSGATE_PASSWORD` is set.
- **`502 Не удалось запросить SMS`**: check bank logs and the provider; the
  bank's SMS timeout is `BANK_SMS_TIMEOUT_SECONDS` (15 seconds by default).
- **SMS arrived but the code is rejected**: use the code from the most recent
  payment challenge before it expires. Editing payment details or requesting a
  new code revokes the previous challenge.
- **No SMS and no error**: check that the bank container logs
  `SMS provider configured: SMSGate` and that the SMSGate phone is online.

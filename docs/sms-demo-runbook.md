# Real-SMS demo runbook

This flow sends a real SMS to the demo signer and requires the code from that SMS
to confirm a payment. It is intended for a live demo, not for production OTP
security (the simulator still uses a fixed `BANK_OTP_CODE`).

## Demo account

The `accountant` seed account is the signer used by the acceptance harness:

- username: `accountant`
- password: `bbagent-demo-123` (or `KC_BOOTSTRAP_USER_PASSWORD` from `.env`)
- phone: `+375295576128`
- bank client: `2000000020`
- sign limit: `5000.00 BYN`

The phone is defined in
`services/profile-service/backend/app/infrastructure/keycloak/bootstrap.py`
and is applied when the Keycloak bootstrap runs.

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
BANK_OTP_CODE=123456
BBAGENT_OTP_SMS_TIMEOUT=20
```

The SMSGate app must be running, connected to the cloud, and the SIM card must
be able to send SMS.

### Generic webhook

```env
SMSGATE_USERNAME=
SMSGATE_PASSWORD=
BANK_SMS_WEBHOOK_URL=https://your-provider.example/send
BANK_SMS_WEBHOOK_TOKEN=<bearer token>
BANK_SMS_REQUIRED=true
BANK_OTP_CODE=123456
BBAGENT_OTP_SMS_TIMEOUT=20
```

The webhook receives `{"to": "+375295576128", "message": "BBAgent: ..."}`.
Use an HTTPS URL.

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
  exec bank python scripts/send_test_sms.py +375295576128 --code 123456
```

Expected output:

```text
gateway=SmsGateGateway
SMS request accepted by the provider
```

If it prints `gateway=LoggingSmsGateway`, the provider variables are missing;
the bank should not start in that case when `BANK_SMS_REQUIRED=true`.

## 5. Confirm a payment

1. Open <http://127.0.0.1:8000> and sign in as `accountant`.
2. Create or open a payment draft (the standard demo amount is
   `1 500 BYN`, which is within the accountant's `5 000 BYN` limit).
3. Click **Получить SMS-код**.
4. Read the code from the SMS on `+375295576128` and enter it.
5. Confirm the payment.

The UI should show the masked phone (`***6128`) and must not show the demo code.

## Troubleshooting

- **Bank exits at startup with `BANK_SMS_REQUIRED`**: neither
  `BANK_SMS_WEBHOOK_URL` nor `SMSGATE_USERNAME`/`SMSGATE_PASSWORD` is set.
- **`502 Не удалось запросить SMS`**: check bank logs and the provider; the
  bank's SMS timeout is `BANK_SMS_TIMEOUT_SECONDS` (15 seconds by default).
- **SMS arrived but the code is rejected**: the code must equal `BANK_OTP_CODE`
  for this simulator; the default is `123456`. The code is not random per
  request yet.
- **No SMS and no error**: check that the bank container logs
  `SMS provider configured: SMSGate` and that the SMSGate phone is online.

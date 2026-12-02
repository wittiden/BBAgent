# BBAgent acceptance runbook

Version 1.1 · 2 December 2026. This is the operational companion to the
[technical completion and acceptance plan](technical-completion-and-acceptance-plan.md).
Record every release result in the [evidence index](evidence-index.md).

## 1. Release inputs to record

Before starting, capture:

- `git rev-parse HEAD` and `git status --porcelain` (must be empty for a release);
- the order of Compose files and the resolved `docker compose config` output;
- image IDs from `docker compose images` and the application image digests;
- the model identifier, weights SHA-256, quantization, runtime and context size;
- `AGENT_LLM_TEMPERATURE`, `AGENT_LLM_MAX_TOKENS`, `COORDINATOR_MAX_STEPS`, agent timeout and bank timeout;
- the bank clock (`GET /admin/clock`) separately from service UTC timestamps;
- fixture hashes for `services/bank/app/data/seed.json` and
  `services/knowledge/data/organizer_synthetic_seed.json`.

Copy `.env.example` to `.env` for a local run and replace the placeholder secrets.
Never commit `.env` or approval codes.

## 2. Clean start

```powershell
docker compose --env-file .env.example config --quiet
docker compose --env-file .env.example up -d --build --wait --wait-timeout 600
docker compose --env-file .env.example ps -a
```

Expected public endpoints (loopback only):

| Service | Address |
|---|---|
| Web / BFF | `http://127.0.0.1:8000` |
| Agent | `http://127.0.0.1:8082` |
| Bank | `http://127.0.0.1:8002` |
| Knowledge | `http://127.0.0.1:8081` |
| Keycloak | `http://127.0.0.1:8180` |

Readiness: `GET /health`, `GET /health/ready` (bank and web), Knowledge
`/readyz`, Keycloak health on `:9000`. The BFF must report Kafka mode; the
acceptance overlay must report `"mode": "kafka"`.

For the isolated acceptance contour use a separate project name and the
overlay that disables public model routing:

```powershell
docker compose --env-file .env.example -p bbagent-acceptance `
  -f docker-compose.yml -f docker-compose.acceptance.yml up --build -d --wait --wait-timeout 600
```

The acceptance Web is published only on `127.0.0.1:18000`.

## 3. Component verification

Run from the repository root unless noted.

```powershell
# Agent (JDK 25+, Maven)
mvn -B -ntp -f services/agent/pom.xml clean verify

# PostgreSQL for the database-backed suites
docker compose --env-file .env.example up -d --wait app_postgres

# Bank
uv run --locked --project services/bank pytest -q services/bank/tests

# Coordinator
uv run --project services/coordinator pytest -q services/coordinator/tests

# Knowledge (the integration test needs the disposable DSN)
$env:KNOWLEDGE_TEST_DATABASE_URL = "postgresql+psycopg://knowledge:knowledge_dev@127.0.0.1:5432/knowledge"
Push-Location services/knowledge
uv run --locked pytest -q tests
Pop-Location

# Web BFF and build
Push-Location services/web
uv run --locked pytest -q tests
Pop-Location
npm.cmd run build --prefix services/web

# Playwright demo suite
npm.cmd test --prefix services/web
```

If a disposable database is not available, record the skipped integration test
explicitly. Do not report the suite as fully green.

## 4. Integrated acceptance

The FakeLLM contour is the deterministic gate. Run:

```powershell
python services/web/e2e/integrated_acceptance.py --url http://127.0.0.1:18000
python services/web/e2e/release_acceptance.py --project bbagent-acceptance `
  --port 18000 --hardware "local acceptance host" --output acceptance-report.json
```

Open `acceptance-report.json` and `acceptance-report.html`. The report records
the commit, dirty-tree flag, hardware, search mode, verifier mode, fixture
hashes, per-case pass/fail, p50/p95 and model usage. A release requires every
case to pass and `working_tree_dirty` to be false.

Then repeat the seven organizer operations manually from the
[walkthrough](technical-completion-and-acceptance-plan.md#suggested-walkthrough):
chat clarification, historical search and repeat with an explicit detail read,
draft and human signature, forecast with assumptions, the four error cases,
cancellation, and “Почему?” after each accepted or rejected workflow. Capture:

- the prompt, run ID and trace ID;
- the bank state before and after every write;
- one approval audit record and one rejection audit record;
- the rendered plan, trace and audit sections from the UI.

## 5. Qualified local model

The defense contour must not send organizer data to a public model. Put the
approved GGUF weights outside git and use the local overlay:

```powershell
$env:LOCAL_LLM_MODEL_DIR = "D:\approved-models"
$env:LOCAL_LLM_MODEL_FILE = "model-Q4_K_M.gguf"
$env:LOCAL_LLM_MODEL_ID = "qualified-local-model"
docker compose --env-file .env.example -p bbagent-local `
  -f docker-compose.yml -f docker-compose.local-llm.yml -f docker-compose.acceptance.yml `
  up --build -d --wait --wait-timeout 900
```

Then run the integrated acceptance against `127.0.0.1:18000` and record the
model hash, runtime and measured latency. The OpenRouter path is only a
synthetic smoke path and must not be used with organizer data.

## 6. Reset, recovery and rollback

- `POST /admin/reset` on the bank restores the seed; scenario controls are
  `POST /admin/scenarios/S4`, `/S5_2000`, `/S5_1999`, `/S7_800`.
- Before repeating the signing acceptance on a persistent local stack, reset the
  bank schema (or recreate the Compose project). A signed-but-not-executed draft
  reserves funds and changes the available balance expected by S1/S13. CI always
  starts a fresh project.
- `POST /admin/clock` sets the bank business date. Use it to reproduce the
  Friday forecast and the date-boundary cases.
- `POST /admin/faults` injects one controlled 500/502/503/504 for a named
  operation; `DELETE /admin/faults` clears it.
- Restart one service with `docker compose ... up -d --no-deps --build <service>`
  and verify that pending outbox events and payment state recover.
- For a failed release, stop the isolated project and restore the previous
  image IDs recorded in section 1. Do not delete volumes before capturing the
  bank and coordinator state.

## 7. Known scope decisions

- Voice is optional; the mandatory acceptance path is text.
- Batch payments, scheduled/recurrent payments and CSV/PDF export are reserve
  items and are not part of the written MVP.
- Full role administration is outside the MVP; the demo checks the signer role
  and limit through Profile/Keycloak and the bank.
- The public OpenRouter route is prohibited for organizer data unless the bank
  gives explicit written permission.

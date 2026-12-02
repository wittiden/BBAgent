# BBAgent evidence index

Updated 2 December 2026. Release base: `20941fb` plus the coverage/uv migration
in the working tree. Re-run the commands in the
[acceptance runbook](acceptance-runbook.md) on the exact defense commit before
signing off.

## 1. Component verification

| Component | Command | Last observed result |
|---|---|---|
| Java Agent | `mvn -B -ntp -f services/agent/pom.xml clean verify` | 258 tests, 0 failures; JaCoCo 78.03% lines / 59.81% branches; coverage check ≥70% passed |
| Bank | `uv run --locked --project services/bank pytest -q services/bank/tests --cov=services/bank/app` | 60 tests passed, 82.62% lines |
| Coordinator | `uv run --locked --project services/coordinator pytest -q services/coordinator/tests --cov=services/coordinator/coordinator_app` | 34 tests passed, 82.08% lines |
| Knowledge | `uv run --locked pytest -q tests --cov=knowledge` with `KNOWLEDGE_TEST_DATABASE_URL` | 29 tests passed, 91.22% lines, migrations/seed/pgvector path |
| Web BFF | `uv run --locked pytest -q tests --cov=backend` with `WEB_TEST_DB_URL` | 27 tests passed, 81.01% lines |
| Profile-service | `uv run --locked pytest -q --cov=app` | 69 tests passed, 86% lines |
| Voice | `uv run --locked pytest -q tests --cov=app` | 15 tests passed, 94% lines |
| Web build | `npm run build` | TypeScript and Vite build passed |
| Playwright demo | `npm test` | 10 demo/fixture scenarios passed (Chromium, memory BFF) |
| Compose | `docker compose config --quiet` (base and acceptance overlay) | Passed |
| MX XSD/engine | Bank MX suites | ISO 20022 examples and lifecycle tests passed |

The 80% coverage target is enforced for the Python components and reported as
the aggregate Codecov project target. Agent line coverage is 78.03% and remains
above its local JaCoCo gate; weighted with the Python components the project is
above 80%. The BFF/React presentation layer is reported separately. Every
skipped test must be listed with its reason in the release report.

## 2. Seven organizer operations

| Operation | Evidence |
|---|---|
| 1. Chat and clarification | `FakeCheckpoint1ScenariosTest` S6/позитивные уточнения; `test_scenarios.py::test_s7_policy_refusal_and_rules_found_and_clarify_resume`; BFF `POST /chat` history tests |
| 2. Dependent chain / repeat | `integrated_acceptance.py::check_repeat` (search + detail read + draft + provenance `20095252`); `FakeCheckpoint1ScenariosTest::looksUpRentDocumentBeforePreparingRepeatPayment` |
| 3. Transaction search | `FakeCheckpoint1ScenariosTest` S2/S3/empty-result; `integrated_acceptance.py::check_transaction_search`; bank filters in `test_api.py` and `test_kafka_commands.py` |
| 4. Draft and human signature | Bank `test_create_patch_and_sign_do_not_debit_until_actual_execution`, `test_otp_is_bound_to_document_version_and_expires`; BFF `test_confirm_timeout_*`; coordinator `test_s4_draft_approval_and_mx_status_flow` |
| 5. Financial forecast | Bank `test_forecast_multi_account_labeling_recurring_and_inflows`; Agent S13 fixtures; Web `check_forecast`; forecast card with components, assumptions and gaps |
| 6. Errors | Agent negative/zero/missing-detail tests; Bank HTTP 500/503 and POL-003 tests; coordinator `test_bank_error_surfaces_trace_id_and_next_step`; BFF safe-error tests |
| 7. Explainability | Agent `explainsInvalidAmountFromThePreviousClarification`, `explainsAnEmptySearchWithItsBankObservation`; coordinator RunUpdated plan/trace/audit test; Web plan, trace, source and audit rendering |

## 3. Scenario matrix

| Scenario | Automated evidence | Status |
|---|---|---|
| S1 | `test_s1_balance_end_to_end`; Agent S1 fixture; Web balance summary | Covered |
| S2 | Agent filtered incoming fixture/total; coordinator transaction classification; release acceptance `S2-incoming` | Covered |
| S3 | Agent top-payee/shares test (code-calculated); release acceptance `S3-analytics` | Covered |
| S4 | Coordinator S4 + Bank sign tests + BFF timeout tests | Covered |
| S5 | Agent 2000/1999 + Bank create/sign reserve tests | Covered |
| S6 | Agent clarify + coordinator choice structure + choice ID continuation test | Covered |
| S7 | Agent POL-003 + Bank Kafka/HTTP refusal tests | Covered |
| S8 | Repeat chain with search, detail read and provenance | Covered |
| S9 | Agent injection fixture + prompt fencing; integrated `S9-untrusted-statement` | Covered |
| S10 | “Why?” after balance, statement, repeat, forecast, refusal, empty search, ambiguity and invalid amount | Covered in the integrated and Agent suites |
| S11 | Coordinator text cancel + BFF/Playwright button cancel | Covered |
| S12 | Worker 503/504 retry, BFF pre/post-sign timeout, bank fault tests | Covered at component level; integrated replay is a Gate D item |
| S13 | Bank forecast + Agent forecast/incomplete + Web forecast card | Covered |

## 4. Requirement ledger

| Area | Evidence |
|---|---|
| FR-01, FR-09, FR-16 | Chat/history/continuation tests; clarification options; saved-trace “why?” |
| FR-02, FR-03 | Balance and statement filters with empty-result guidance |
| FR-04 | Code-side totals and shares in the Agent transaction answer |
| FR-05, FR-06, FR-07 | Candidate choices, draft fields/validation, OTP/version/challenge tests |
| FR-08, FR-14 | S4 dependent chain and S8 historical document provenance |
| FR-10, FR-11 | Answer text/sources and plan/trace/audit panels |
| FR-12, FR-17 | Safe errors, retries, button/text cancellation |
| FR-20 | Dated currency-scoped forecast with components, assumptions and gaps |
| FR-22 | Bank signer role/limit tests and BFF `can_sign` enforcement |
| NFR-01 | `release_acceptance.py` records p50/p95 and per-case duration |
| NFR-02, NFR-03 | Decimal math in Bank/Agent; temperature capped at 0.1 |
| NFR-04 | Bank idempotency and BFF `Idempotency-Key` tests |
| NFR-05 | Agent 503/504 mapping, coordinator retries, BFF timeouts |
| NFR-06 | Compose, `.env.example`, pgvector PostgreSQL and controlled bank clock |
| NFR-07, SEC-09 | Structured JSON logs, append-only coordinator audit, run/trace/rule IDs |
| NFR-08 | Component suites and coverage denominator above |
| NFR-09 | Maven verify, `tsc`, Ruff, Vite build and C4 diagrams |
| NFR-10 | Coordinator prompt budget/steps and Agent publication/inference budget |
| SEC-01, SEC-02, SEC-12 | No execution action in the Agent; one-use OTP bound to signer/version/TTL; human signing boundary |
| SEC-03, SEC-04 | Bank policy/POL-003, ownership and ID provenance checks |
| SEC-05, SEC-06, SEC-10 | Prompt fencing, PII tokenization/masking, safe errors |
| SEC-07, SEC-08 | Owner-scoped runs and payments; rate limits and bounded inputs |
| SEC-11 | Secrets only in environment; lock files and `.env` excluded |
| EXP-01, EXP-02 | Visible 2–5-step plan and live trace with purpose, masked arguments, status, duration |
| EXP-03–EXP-07 | Source cards, assumptions, rule IDs, clarifications, status and next step |
| EXP-08, EXP-09 | Saved-trace “why?” and per-run audit view |

Reserve items FR-18, FR-19 and FR-21 remain out of the written MVP and are
documented as scope decisions in the runbook.

Stretch-item disposition:

| Item | Decision |
|---|---|
| FR-13 tax obligation | The bank exposes `/api/v1/clients/{id}/obligations` with amount, due date and account; a dedicated chat-to-draft flow is not selected for the written MVP and is not part of the seven scored operations. |
| FR-15 audit UI | Implemented as the per-run audit view backed by append-only coordinator events and masked details. |
| FR-17 cancellation | Implemented by button and by text; the bank returns `CANCELLED` and the OTP challenge is revoked. |
| FR-22 signer authority | Implemented for the demo signer/limit; full role administration remains outside the MVP. |

## 5. Data provenance

The normalized Knowledge fixture (`services/knowledge/data/organizer_synthetic_seed.json`)
records 10 clients, 18 account relationships, 15 balance records, 15 counterparties,
30 documents and 6 clients with documents. The bank seed
(`services/bank/app/data/seed.json`) keeps the organizer client/account identifiers
and adds explicitly synthetic controls: the demo counterparties, the second «Агро»
candidate and the S9 injected purpose. Control records are labelled in the seed
`source` field and must not be presented as organizer rows.

Known reconciliation difference: the bank runtime exposes 15 accounts, 22
counterparties and 34 documents because it includes control fixtures; the three
balance-only organizer relationships without bank-side balances remain visible in
Knowledge and are not fabricated into client-facing bank balances. Record this
difference in every Gate A reconciliation and do not silently merge the two counts.

## 6. Integrated FakeLLM acceptance

`release_acceptance.py` against the isolated Compose project passed **11 of 11**
cases on 2 December 2026: balance, statement/period follow-up, empty search,
S2 incoming, S3 analytics, S9 untrusted statement, negative amount, missing
parameters, S6 ambiguity, S13 forecast, S8 repeat with signing/replay, scope,
rule source, policy refusal and the chat-confirmation boundary. Recorded p50 was
**2,158 ms** and p95 **8,626 ms** on the local host. The run used FakeLLM, so it
proves orchestration, contracts, bank state and UI snapshots, not live-model
quality. The rendered report is [acceptance-report.json](../services/web/acceptance-report.json)
and [acceptance-report.html](../services/web/acceptance-report.html); the runbook command regenerates both.

## 7. Gate status

| Gate | Status | Remaining action |
|---|---|---|
| A. Clean environment, data, contracts | Local component/Compose checks and the isolated stack pass | Re-run from a clean checkout on the defense machine and record image IDs |
| B. Qualified model and seven flows | FakeLLM integrated 11/11; local model overlay provided | Run the exact defense GGUF through `release_acceptance.py` and record the hash/latency |
| C. Safety, errors, observability | Component tests, S9 integrated and UI audit pass | Repeat S12 and two-identity isolation on the integrated stack |
| D. Clean rehearsal | Not yet on the exact defense build | Follow the runbook end to end and attach the dated report |

The evidence from the earlier `01c1434 + dirty tree` run is retained for history
only and must not be used as the release result.

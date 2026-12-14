# QuickDrop - Rider Payout Dispute Desk

[![CI](https://github.com/nikvermaaa/Quickdrop/actions/workflows/ci.yml/badge.svg)](https://github.com/nikvermaaa/Quickdrop/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/docker-compose-blue.svg)](docker-compose.yml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688.svg)](https://fastapi.tiangolo.com)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16--alpine-336791.svg)](https://www.postgresql.org/)
[![Python](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/)
[![Evals](https://img.shields.io/badge/Evals%20Pass%20Rate-100%25%20(24%2F24)-success.svg)](evals/run.py)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

An automated, audit-compliant conversational AI agent and operations console built for **QuickDrop's ~5,000 delivery riders**. The system audits rider payout disputes, settles eligible adjustments through PaySwift, and routes exceptions to an operations console. Riders can use Telegram or a trusted messaging gateway.

---
## Operations Console

The Operations Console provides real-time visibility into the agent's decisions and enables human-in-the-loop governance:

![QuickDrop Operations Console](docs/ops_console.png)

### Dashboard Capabilities:
- **Pending Operations Queue:** Review claims exceeding ₹200 or repeat daily claims with 1-click **Approve** (triggers PaySwift disbursement) or **Reject** actions.
- **Rider Trace & Audit Log:** Search any Rider ID (e.g., `R089`, `R027`) to inspect the chronological event sequence (`message_in`, `tool_call`, `decision`, `reply`).
- **Interactive Message Simulator:** Type custom Hinglish or English messages into the built-in simulator with preset scenario shortcuts (`Surge`, `Incentive`, `Unpaid Order`) to test agent behavior in real time.

---

## Telegram Bot Support Experience

QuickDrop riders can interact directly with the dispute agent through Telegram (`QuickDropSupportBot`), with bilingual onboarding, account linking, multi-day payout breakdowns, and Ops escalation.

### 1. Bilingual onboarding and account linking
Riders choose English or Hindi / Hinglish, then link their signed-in QuickDrop account with a one-time code. The screenshot shows the historical demo, where a fixture phone number selects a sample rider.

![Telegram Bot Onboarding & Phone Verification](docs/telegram_onboarding.png)

### 2. Natural Language Date Range & Payout Calculation Breakdown
The agent understands natural language date range queries (e.g., *"mera 16sep se 20 sep tak ka payment calculation can you explain"*), relative dates (*"kal"*, *"ek din pehle"*, *"do din pehle"*), and duration requests (*"7 din ka hisaab"*). It aggregates completed trips, incentives, and penalties across the range, providing an itemized daily breakdown alongside the payout policy formula:

![Telegram Bot Date Range Calculation](docs/telegram_date_range_calc.png)

### 3. Payout Ledger Auditing & Policy Exception Escalation
When a rider asks to audit a previous day's earnings (*"mere kal ke paise pure nhi ayye hai"*), the agent audits historical records against company policy. If the rider provides a valid exception reason (e.g., trip cancellation due to an accident during delivery), the agent empathetically acknowledges the situation and automatically routes the penalty waiver to the human Ops team:

![Telegram Bot Audit and Exception Escalation](docs/telegram_audit_escalation.png)

---

## Contents

- [System architecture](#system-architecture)
- [Run the demo or configure live mode](#how-to-run)
- [Operational alerts](#operational-alerts)
- [Evaluation and CI](#evaluation-and-ci)
- [API reference](#api-reference)
- [Payout policy](#policy--financial-rules-engine)

## Overview & Business Context

In hyper-local delivery operations, riders frequently submit payout grievances over WhatsApp in natural Hinglish or English (e.g., *"bhai kal ka payout kam aaya hai"*, *"order T926334 ka surge nahi mila"*). 

Previously, operations executives manually cross-referenced CSV logs and calculated fare adjustments, causing a 2-day turnaround that frustrated delivery partners. This service automates the workflow:
1. **Sub-second WhatsApp Webhook Processing:** Ingests incoming messages and returns structured replies under 1,000ms.
2. **Deterministic Financial Auditing:** Calculates fares, distance rates, surge multipliers, cancellation penalties, and daily incentives using strict Python policy logic.
3. **Automated Micro-Disbursements:** Instantly pays verified underpayments ($\le ₹200$, max 1 auto-pay per rider per day) via PaySwift.
4. **Human-in-the-Loop Operations Routing:** Amounts above ₹200, additional adjustments on the same IST business day, and policy exceptions are sent to Ops. The audit rejects dates outside the seven-day dispute window.

---

## System Architecture

The service is composed of three containerized services managed via Docker Compose:
- **`app` (FastAPI):** Houses the agent orchestrator, policy engine, dual LLM provider layer, Telegram bot service (`python-telegram-bot`), and the Jinja2 Operations Console.
- **`postgres` (PostgreSQL 16):** Stores relational rider profiles, historical trip records, daily payout ledger lines, turn-by-turn trace events, and ops queues.
- **`payswift` (Mock Sandbox):** Simulates the core banking and payout ledger with realistic idempotency checking and latency.

```mermaid
flowchart TD
    %% Inbound Channels
    subgraph Inbound["1. INBOUND TRAFFIC"]
        Rider["📱 Rider (Telegram / WhatsApp)"]
        Eval["🧪 Eval Runner (evals/run.py)"]
        OpsUser["💻 Ops Team (/ops Dashboard)"]
    end

    %% Gateway & Security
    subgraph Gateway["2. FASTAPI SERVICE (:8000)"]
        Webhook["POST /messages Endpoint"]
        Idemp["Idempotency Filter (ProcessedMessage)"]
        Security["Security Guardrails\n• Cross-Account Anti-Spoofing\n• Prompt Injection Defense"]
        Webhook --> Idemp --> Security
    end

    %% Core Dual-Engine Architecture
    subgraph CoreEngine["3. DUAL-ENGINE REASONING & FINANCE LAYER"]
        subgraph PolicyEngine["Deterministic Policy Engine (Python)"]
            Math["Fare Audit: ₹25 + (km-2)×6 × surge"]
            Incentive["Daily Incentive (≥12 orders: ₹150)"]
            Window["7-Day Dispute Window Validation"]
        end

        subgraph ConversationalAI["Conversational AI Layer (app/llm.py)"]
            LLM["Empathetic Hinglish Communication\n• Google Gemini (1.5-flash)\n• Groq Cloud (llama-3.1-8b)\n• Offline Deterministic Fallback"]
        end
    end

    %% Routing Decisions
    subgraph Routing["4. FINANCIAL DECISION & ROUTING"]
        DecisionNode{"Dispute Evaluation"}
        AutoPay["Auto-Disburse (≤ ₹200)\n• Max 1 auto-pay/rider/day"]
        OpsQueue["Queue for Human Review\n• Claims > ₹200 (Approvals)\n• Accidents & GPS (Escalations)"]
    end

    %% Infrastructure & External Systems
    subgraph Storage["5. STORAGE & EXTERNAL SERVICES"]
        Postgres[("🗄️ PostgreSQL Database (:5432)\n• Riders, Trips & Payout Lines\n• Audit Traces (GET /trace)\n• Pending Ops Items")]
        PaySwift[("💳 PaySwift Banking Sandbox (:8081)\n• Instant Micro-Disbursements")]
    end

    %% Connections
    Rider --> Webhook
    Eval --> Webhook
    OpsUser --> Webhook

    Security --> PolicyEngine
    PolicyEngine <-->|Query Historical Trips| Postgres

    PolicyEngine --> DecisionNode
    DecisionNode -->|Discrepancy ≤ ₹200| AutoPay -->|Disburse| PaySwift
    DecisionNode -->|Amount > ₹200 or Exception| OpsQueue -->|Store Item| Postgres

    DecisionNode -->|Verified Facts| ConversationalAI
    ConversationalAI -->|Polite WhatsApp / Telegram Reply| Rider

    Gateway -.->|Turn-by-Turn Trace| Postgres
```

---

## Agent Design: Code vs. Model Decision Boundaries

To prevent financial leakage while maintaining human-like conversational warmth, this project enforces strict separation of concerns between code-level financial guardrails and model-level conversational reasoning:

| Responsibility | Controlled By | Enforcement Mechanism |
| :--- | :--- | :--- |
| **Trip Fare Calculation** | **Deterministic Code** | Pure Python implementation of $(25 + \max(0, \text{km} - 2) \times 6) \times \text{surge}$, rounded half-up (`ROUND_HALF_UP`). Zero model hallucination risk. |
| **Daily Incentive Eligibility** | **Deterministic Code** | Aggregates completed trips per rider per calendar day in IST (UTC+5:30). If count $\ge 12$, the audit checks the outstanding balance against the ₹150 entitlement. |
| **Payout Cap & Limits** | **Deterministic Code** | Hard limits: auto-pay is strictly capped at $\le ₹200$ and allowed only once per rider per day. All disbursements require PaySwift idempotency keys. |
| **Security & Isolation** | **Deterministic Code** | Requires a trusted gateway or a verified Telegram account in live mode. Staff access is checked independently. |
| **Natural Language Understanding** | **Model (LLM / Fallback)** | Classifies ambiguous intent within a deadline. Code parses trip IDs and dates and determines any financial effects. |
| **Conversational Tone & Empathy** | **Model (LLM / Fallback)** | The model can polish non-financial wording. Server templates report verified financial information and payment status. |

---

## Key Features

1. **Deterministic Payout Safety:**
   - Moves money strictly according to audited ledger differences (`expected_payout - actual_paid`).
   - Resolves multi-issue disputes (e.g. ₹15 surge underpayment auto-paid immediately, and ₹10 duplicate penalty routed to Ops approval).
2. **Zero-Dependency Portability (CI/CD Ready):**
   - Runs in `offline` mode without external service keys.
   - Ready for automated evaluation pipelines on GitHub Actions or fresh environments.
3. **Pluggable Multi-Provider LLM Integration:**
   - Supports an active **Google Gemini** or **Groq** model as an optional provider.
   - Built-in latency timeouts (800ms) with automatic fallback to prevent webhook dropouts.
4. **Comprehensive Ops Management Console:**
   - Web interface at `http://localhost:8000/ops` to review pending items, inspect turn-by-turn trace reasoning, and test live messages.
5. **Interactive Bilingual Telegram Bot:**
   - Real-time mobile experience with language selection (`English` / `Hinglish`), one-time account linking, and an inactivity monitor.
   - Supports natural grievance resolution, policy exception escalations, and audit explanations directly on Telegram.
6. **Natural Language Date Range & Relative Offset Understanding:**
   - Interprets explicit date ranges (*"16 sep se 20 sep tak"*), relative day offsets (*"ek din pehle"*, *"do din pehle"*, *"kal"*), and duration queries (*"7 din ka hisaab"*).
   - Aggregates trips, penalties, and incentives across the requested window, returning a day-by-day itemized breakdown and formula explanation.

---

## How to run

### Local demo

Docker Compose v2 and Python 3.12 are used by the test stack.

```bash
docker compose up --build --wait
curl --fail http://localhost:8000/ready
```

The local stack binds ports to localhost. Open `http://localhost:8000/ops` for the demo console, or install the Python requirements and run `python chat.py`. The synthetic dataset covers September 12 through December 6, 2026, India time. Custom simulator messages use the current time. The dashboard sample buttons replay December 6 cases. Compose imports new fixture rows on demo startup and keeps the PaySwift sandbox ledger in a separate Docker volume. The application also supports a local `sqlite+aiosqlite:///./quickdrop.sqlite` database URL.

To try Telegram with demo accounts, set `TELEGRAM_BOT_TOKEN` in `.env`, recreate the app container, and send `/start` in a private chat. Pick a language and enter a sample rider phone from [riders.csv](data/riders.csv). `TELEGRAM_REFERENCE_DATE` is an optional demo clock. Send `Hi` to reopen an inactive, already-linked session.

For interview demonstrations, keep `QUICKDROP_DEMO_MODE=true`. Send `/switch` or `/logout`, then enter another sample phone number. Demo account selection requires no OTP. Each rider has their own dataset and settlement history, so returning to a rider restores access to their existing records. In live mode, `/switch` is unavailable. After logout, signing in requires a fresh one-time `/link` code issued through the signed-in rider account. The bot exposes no rider directory.

### Live configuration

Set `QUICKDROP_DEMO_MODE=false`. Use a TLS reverse proxy and configure:

- `QUICKDROP_OPS_USERNAME`, `QUICKDROP_OPS_PASSWORD`, and the public console URL in `QUICKDROP_OPS_ORIGIN`. The console uses HTTP Basic authentication.
- `QUICKDROP_GATEWAY_TOKEN` in the application and the trusted messaging gateway. The gateway must authenticate providers and riders before submitting the verified identity to QuickDrop. Keep the token server-side.
- A live database with authoritative riders, trips, and payout lines, plus `PAYSWIFT_BASE_URL` and any required `PAYSWIFT_API_TOKEN`. The Compose provider is a sandbox.
- For Telegram, use one long-polling worker. A signed-in gateway requests `POST /telegram/link` for the authenticated rider, then delivers the code to that rider through the signed-in app. The rider sends `/link CODE` to the bot in a private chat. Codes are single-use and expire after ten minutes. Sessions created before verified linking must link again.
- For optional LLM intent classification, set `LLM_PROVIDER=gemini` or `groq`, its API key, and an active model ID. Offline mode is the default. Each model call has an 800 ms deadline.

Startup adds the legacy phone and Telegram verification columns without replacing existing rider data. Bring existing financial settlements into agreement with the live provider before enabling payouts on a database with legacy activity. Confirm the provider supports durable idempotency for the full reconciliation window.

## Operational alerts

The Ops console shows active alerts when loaded. `GET /ops/monitoring` returns the current counts, Telegram polling status, and alert codes for a monitor. It uses the same staff authentication as the console in live mode. The background check logs an `ops_alert_opened` warning and an `ops_alert_resolved` event once per state transition in each running app instance. Route those events through your deployment's log monitoring to receive notifications.

| Alert code | Default trigger | Configuration |
| --- | --- | --- |
| `aging_payouts` | An automatic payout or staff-approved payout has awaited confirmation for at least 15 minutes. | `QUICKDROP_OPS_PAYOUT_ALERT_AGE_SECONDS` |
| `ops_queue_backlog` | At least 25 Ops items are pending or processing. | `QUICKDROP_OPS_QUEUE_ALERT_COUNT` |
| `telegram_polling` | Three consecutive poll or update-processing failures, or two minutes without a successful poll. A successful empty poll counts as healthy. | `QUICKDROP_OPS_TELEGRAM_ALERT_FAILURES`, `QUICKDROP_OPS_TELEGRAM_ALERT_STALE_SECONDS` |

The background check runs every 60 seconds by default. Set `QUICKDROP_OPS_MONITOR_INTERVAL_SECONDS` to change it. Telegram monitoring reflects the app instance running the bot. Keep Telegram long polling on one instance and scrape that instance for its polling health.

## Evaluation and CI

Use a disposable demo stack. The runner clears the app and sandbox payment state before every conversation.

```bash
python -m pip install -r requirements.txt
python -m unittest discover tests
QUICKDROP_ENABLE_TEST_RESET=true PROVIDER_CHAOS=off docker compose up --build --wait
python evals/run.py http://localhost:8000
```

CI runs the unit and regression suite, builds the Compose stack, waits for readiness, and runs the 24 checked-in scenarios. It also runs the PostgreSQL concurrency tests in temporary schemas, covering duplicate deliveries and competing Ops actions. A failed reset or dependency request fails the evaluation.

## API reference

| Endpoint | Method | Access and behavior |
| --- | --- | --- |
| `/health` | GET | Process liveness |
| `/ready` | GET | Database and PaySwift readiness |
| `/messages` | POST | Trusted gateway token in live mode. Takes `message_id`, `rider_id`, and `text`. An optional `received_at` overrides the clock in demo mode. |
| `/telegram/link` | POST | Trusted gateway token. Takes `rider_id` and returns a short-lived account link code. |
| `/ops`, `/ops/pending`, `/trace/{rider_id}` | GET | Staff access in live mode |
| `/ops/monitoring` | GET | Staff access in live mode. Returns the operational alert state and supporting counts. |
| `/ops/{item_id}/approve`, `/ops/{item_id}/reject` | POST | Staff access in live mode. Approval stays in processing when confirmation is uncertain and can be retried with the original payment key. |
| `/test/reset` | POST | Available only on a demo stack with reset explicitly enabled. Supports optional `rider_id`. |

## Policy & Financial Rules Engine

All calculations adhere strictly to the QuickDrop Ops & Finance specification:
1. **Trip Fare Formula:**
     Trip Fare = round( (25 + max(0, distance_km - 2) * 6) * surge_multiplier )
   - Base fare covers up to the first 2.0 km at ₹25.
   - Additional distance is billed at ₹6/km.
   - Surge multiplier applies to the total trip fare (base + distance).
   - Rounded to nearest integer using standard half-up rounding (`0.5 -> 1.0`).
2. **Daily Incentive:**
   - Completed orders completed within the same calendar day in Indian Standard Time (IST, UTC+5:30).
   - If $\ge 12$ completed trips, an incentive of ₹150 is due.
3. **Cancellation Penalties:**
   - Rider cancellations (`cancelled_by_rider`): ₹10 penalty.
   - Customer cancellations (`cancelled_by_customer`): ₹0 payout and ₹0 penalty.
4. **Dispute Window:**
   - Valid claims must have occurred within the last 7 calendar days relative to `received_at`.
5. **Auto-Pay Limits & Safety:**
   - Auto-disbursement limit: $\le ₹200$ per dispute.
   - Daily auto-pay frequency: strictly once per rider per day.
   - Amounts exceeding ₹200 or repeat payouts are routed to `/ops/pending`.

---

## Edge Cases & Data Anomalies Handled

During evaluation benchmarking, several real-world data discrepancies were identified and safeguarded:

1. **Rider ID Zero-Padding Discrepancies (`R7` vs. `R007`):**
   - In `data/trips.csv`, row 573 recorded `rider_id = "R7"`, while the WhatsApp webhook delivers `R007`.
   - *Fix:* Added `normalize_rider_id()` in both seed migrations and policy engines to normalize IDs (`R7` $\to$ `R007`).
2. **Distance Unit Inconsistency (Meters vs. Kilometers):**
   - In `data/trips.csv` row 586 (`T370503`), distance was logged as `5000.0` (meters) instead of `5.0` (km).
   - *Fix:* Added automated unit threshold detection: the demo importer normalizes the fixtures’ meter values, which start at 800.
3. **Date Parsing vs. Order Count Disambiguation:**
   - Regex patterns in messages like *"12 se zyada order"* or *"18 ko 12 order complete kiye"* previously confused the count `12` with the 12th of September.
   - *Fix:* Enhanced calendar extraction requiring explicit date markers (`ko`, `tarikh`, `sep`, `sept`, `th`).
4. **Multi-Order Batch Auditing:**
   - In messages referencing multiple trip IDs (e.g. `T795007` and `T206956`), the engine audits and aggregates all referenced orders in a single claim.
5. **Multi-Date Disputes (Auto-Pay + Ops Escalation Split):**
   - Every eligible date gets a settlement decision. The first eligible group of ₹200 or less can use the rider’s daily automatic slot. Remaining groups go to Ops.
6. **Date Range and Relative Offset Query Parsing:**
   - Handled dynamic relative timeframes (*"ek din pehle"*, *"do din pehle"*, *"kal"*) and multi-day date ranges (*"16 sep se 20 sep tak"*, *"7 din ka hisaab"*), querying all active records across the requested period and generating per-day itemized breakdowns anchored to reference dates.

---

## Assumptions Made

1. **Timezone Standardization:** All day boundaries are evaluated according to Indian Standard Time (IST, UTC+5:30).
2. **7-Day Eligibility Window:** Evaluated against the `received_at` timestamp of the incoming message.
3. **Ledger as Source of Truth:** PaySwift's ledger serves as the authoritative source of truth for payment reconciliation. Transient errors (429 rate limits, 5xx chaos) are handled via exponential backoff retries.
4. **Webhook Idempotency:** Duplicate messages reuse their recorded decision. Unconfirmed payments can be retried with the original payment key.

---

## License

See [LICENSE](LICENSE).

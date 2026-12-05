# Autonomous AI Agent Platform

An operations agent that takes a plain-language instruction, plans it, calls typed business
tools, stops for a human before anything that changes data, and returns a summary built
from verified tool output. The backend is the product; the web console sits on top of it.

> "Check all pending orders for customer 1234, identify those delayed by more than five
> days, create a support ticket for each delayed order, and summarize the results."

That instruction produces a run that:

1. reads the customer's orders (`get_customer_orders`, low risk, runs at once);
2. applies the delay rule deterministically (`identify_delayed_orders`);
3. proposes one `create_support_ticket` per delayed order, and **pauses**: each ticket
   needs an approver's decision, bound to the exact arguments shown;
4. after approval, creates each ticket once (a second run reports the ones already open
   instead of duplicating them, and does not ask anyone to approve those);
5. re-reads the tickets (`get_ticket_status`) and writes a summary in which every id comes
   from a tool result, not from the model's prose.

It runs fully offline with a deterministic mock model (`LLM_PROVIDER=mock`), or with
OpenAI (`LLM_PROVIDER=openai`). Against `gpt-4.1-mini` the evaluation passes 12 of 12
scenarios; how it got there is in [evaluation](docs/architecture/evaluation.md).

## Contents

- [Architecture](#architecture)
- [Run it](#run-it)
- [API](#api)
- [Tools](#tools)
- [Configuration](#configuration)
- [Deploy](#deploy)
- [Tests, lint and evaluation](#tests-lint-and-evaluation)
- [Project layout](#project-layout)
- [Limitations](#limitations)
- Deeper docs: [system design](docs/architecture/system-design.md) ·
  [execution lifecycle](docs/architecture/agent-execution-lifecycle.md) ·
  [tool calling](docs/architecture/tool-calling.md) ·
  [security and threat model](docs/architecture/security.md) ·
  [evaluation](docs/architecture/evaluation.md) ·
  ADRs [001](docs/decisions/ADR-001-agent-orchestration.md),
  [002](docs/decisions/ADR-002-tool-execution-security.md),
  [003](docs/decisions/ADR-003-memory-strategy.md)

## Architecture

A modular monolith with hexagonal boundaries: the domain and agent code depend on
protocols (`app/domain/ports.py`), and adapters for PostgreSQL, Redis and the LLM providers
are wired in `app/container.py`.

```mermaid
flowchart LR
  UI[Web console<br/>React + Vite] -->|/api, X-API-Key| API[FastAPI]
  API --> SVC[AgentService]
  SVC --> G[LangGraph state machine<br/>10 nodes]
  G --> LLM[LLM gateway<br/>OpenAI or mock]
  G --> EX[ToolExecutor<br/>validate, authorize, approve, idempotency]
  EX --> TOOLS[6 typed tools]
  TOOLS --> PG[(PostgreSQL<br/>orders, tickets, runs,<br/>steps, approvals, audit)]
  SVC --> PG
  SVC --> RD[(Redis<br/>rate limit, run locks)]
```

Key decisions:

- **Explicit graph, own persistence.** LangGraph provides the state machine; the state is
  saved with one step row after every node, in our tables. Approval pauses the run
  (`request_approval → END`); a decision resumes it through a `START` router. A run waiting
  for approval survives a process restart. ([ADR-001](docs/decisions/ADR-001-agent-orchestration.md))
- **One path for every tool call.** Parse → known tool → schema → permission snapshot of
  the human who started the run → loop and rejection guard → approval policy → approval
  consumed atomically → idempotency key → bounded retries for idempotent tools only.
  ([ADR-002](docs/decisions/ADR-002-tool-execution-security.md))
- **The model never states the facts.** The final summary is rendered from tool results
  and the ticket store; the model's closing note is shown separately and labelled as such.
- **Memory is narrow.** Short-term memory is the run state. Long-term memory stores only
  allow-listed facts derived from tool output, expires after 30 days and can be erased
  through the API. ([ADR-003](docs/decisions/ADR-003-memory-strategy.md))

## Run it

### With Docker Compose (recommended)

Requires Docker. Host ports: 8080 (web), 8010 (API), 5434 (PostgreSQL), 6381 (Redis);
set `WEB_PORT` / `API_PORT` if those are taken.

```bash
docker compose up -d --build
```

- Web console: <http://localhost:8080>. Paste the demo key `local-demo-operator-key`
  (operator + approver), then press "Use the delayed-orders example".
- API docs (OpenAPI): <http://localhost:8010/docs>
- Prometheus metrics: <http://localhost:8010/metrics>

The `migrate` service applies the Alembic migrations and seeds three customers and ten
orders. Order dates are relative to the day the seed runs, so the delayed set (ORD-1001 and
ORD-1002 for customer 1234) is only right on that day; they do not move afterwards. Each
`docker compose up -d` re-runs `migrate`, which rewrites the demo orders' dates to today
and leaves customers and tickets alone (or run `docker compose run --rm migrate`). The demo keys in `docker-compose.yml` are for local use only; set `API_KEYS` in
`.env` for anything else.

To use OpenAI instead of the mock, put `LLM_PROVIDER=openai` and `OPENAI_API_KEY=...` in a
`.env` file (git-ignored) and restart the `api` service.

### Without Docker

Python 3.12+, PostgreSQL and optionally Redis.

```bash
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env            # adjust DATABASE_URL / REDIS_URL
alembic upgrade head
python -m app.infrastructure.database.seed
uvicorn app.main:get_app --factory --reload
```

With `REDIS_URL` empty the API falls back to an in-process coordinator, which is fine for
one instance and wrong for several. The console runs with `npm ci && npm run dev` in
`frontend/`; Vite proxies `/api` to `API_URL` (default `http://localhost:8000`).

### Try it with curl

```bash
KEY=local-demo-operator-key
curl -s -X POST localhost:8010/api/v1/agent/executions -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d '{"instruction": "Check all pending orders for customer 1234, identify those delayed by more than five days, create a support ticket for each delayed order, and summarize the results."}'
# 202 with the execution id. Poll it:
curl -s localhost:8010/api/v1/agent/executions/<id> -H "X-API-Key: $KEY"
# When status is AWAITING_APPROVAL, read pending_approval, then:
curl -s -X POST localhost:8010/api/v1/agent/executions/<id>/approve -H "X-API-Key: $KEY" \
  -H "Content-Type: application/json" -d '{"approval_id": "<approval id>", "comment": "ok"}'
```

## API

All routes are under `/api/v1` and need an `X-API-Key` header, except `/health`.

| Method | Path | Permission | Purpose |
|---|---|---|---|
| POST | `/agent/executions` | `executions:create` | Start a run (202). An optional `Idempotency-Key` header returns the same run on retry. |
| GET | `/agent/executions` | `executions:read` | List runs (paged). |
| GET | `/agent/executions/{id}` | `executions:read` | Status, plan, actions, metrics, summary, pending approval. |
| GET | `/agent/executions/{id}/steps` | `executions:read` | The node-by-node trace (paged). |
| POST | `/agent/executions/{id}/approve` | `approvals:decide` | Approve the pending action; the run resumes. |
| POST | `/agent/executions/{id}/reject` | `approvals:decide` | Reject it; the model is told and has to work around it. |
| POST | `/agent/executions/{id}/cancel` | `executions:cancel` | Cancel a running or waiting run. |
| GET | `/tools` | `tools:read` | Tool catalogue with risk, permissions, timeout and schema. |
| GET | `/health` | none | Database and Redis checks. |
| GET | `/metrics/summary` | `executions:read` | Runs by status, approvals, tokens, cost. |
| GET | `/agent/graph` | `executions:read` | The graph as Mermaid. |
| GET / DELETE | `/memory/{scope}` | `memory:manage` | Inspect or erase long-term memory. |

Errors share one shape: `{"error": {"code", "message", "details", "request_id"}}`.
Prometheus metrics are served at `/metrics` (outside `/api/v1`).

Roles: `viewer` reads; `operator` starts and cancels runs and may read orders and read or
write tickets; `approver` decides approvals; `admin` has every permission, including
notifications and memory management. Combine with `+`, e.g. `operator+approver`.

## Tools

| Tool | Risk | Permission | Timeout | Idempotent | Notes |
|---|---|---|---|---|---|
| `get_customer_orders` | low | `orders:read` | 5 s | yes | Optional status filter. |
| `get_order_details` | low | `orders:read` | 5 s | yes | One order by id. |
| `identify_delayed_orders` | low | `orders:read` | 5 s | yes | Deterministic: open order more than N days past its promised date; optional status filter. |
| `create_support_ticket` | medium (configurable to high) | `tickets:write` | 10 s | by business key | Re-checks ownership and the delay rule; one open ticket per customer, order and category. |
| `get_ticket_status` | low | `tickets:read` | 5 s | yes | |
| `send_notification` | high | `notifications:send` | 10 s | no | Simulated and audited; never retried. |

There is no shell, SQL, HTTP or code-execution tool. Details in
[tool calling](docs/architecture/tool-calling.md).

## Configuration

Every setting comes from the environment; `.env.example` lists them all with defaults.
The ones that matter most:

| Variable | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | `mock` | `mock` (offline, deterministic) or `openai`. |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | empty, `gpt-4.1-mini` | Read only when the provider is `openai`. |
| `API_KEYS` | empty | `subject:role[+role]:key`, comma separated. Kept in memory only as SHA-256 digests. |
| `APPROVAL_MIN_RISK` | `MEDIUM` | Actions at or above this risk need a human. |
| `TICKET_RISK_LEVEL` | `MEDIUM` | `HIGH` treats tickets like notifications. |
| `ALLOW_SELF_APPROVAL` | `true` | `false` requires a second person (four-eyes rule). |
| `AGENT_MAX_ITERATIONS`, `AGENT_MAX_TOOL_CALLS`, `AGENT_EXECUTION_TIMEOUT_S` | 12, 20, 300 | Hard limits per run. |
| `AGENT_LOOP_MAX_REPEATS` | 2 | The same action proposed more often than this stops the run. |
| `DELAY_THRESHOLD_DAYS` | 5 | The business rule's threshold. |
| `DISABLED_TOOLS` | empty | Comma-separated tool names to switch off. |
| `MEMORY_RETENTION_DAYS` | 30 | Long-term memory expiry. |
| `EXECUTION_MODE` | `background` | `inline` runs the graph inside the request (used by tests). |
| `APP_ENV` | `development` | `production` turns on the startup guards in [deployment](docs/deployment.md). |
| `STATIC_DIR` | empty (`/app/static` in the image) | Built console served by the API; empty means API only. |
| `EXPOSE_METRICS` | `true` | `false` removes the unauthenticated `/metrics` endpoint. |
| `SEED_DEMO_DATA` | `false` | Seed at startup, or refresh the demo orders' dates if already seeded. |

## Deploy

`render.yaml` deploys one web service on Render's free plan (API and console from the same
Docker image, migrations at start) with PostgreSQL on Neon. In production the API refuses
the local demo keys and short keys, and the Blueprint uses the mock model. Steps, guards
and free-plan limits are in [deployment](docs/deployment.md).

## Tests, lint and evaluation

```bash
ruff check app tests alembic/env.py && ruff format --check app tests alembic/env.py
mypy                                   # strict
pytest -q                              # unit, integration, e2e, evaluation suite
python -m app.evaluations.runner       # writes evaluation/results/mock-latest.json
```

Integration tests use SQLite by default. Point them at real services to also run the
PostgreSQL and Redis variants, as CI does:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://agent:agent@localhost:5434/agent_test \
TEST_REDIS_URL=redis://localhost:6381/15 pytest -q
```

Last local run (2026-12-05): 108 passed with PostgreSQL and Redis enabled (101 passed, 7 skipped without them); ruff and strict mypy clean; evaluation 12
of 12 scenarios with the mock provider and 12 of 12 with OpenAI `gpt-4.1-mini`. What that evaluation measures, and what it
does not, is in [evaluation](docs/architecture/evaluation.md).

## Project layout

```
app/
  domain/          entities, enums, business rules, structured agent models, ports
  agents/          graph (orchestrator), nodes, planner, tool executor, state, service
  tools/           tool schemas, registry, implementations
  approvals/       approval policy and service
  memory/          short-term (run state) and long-term (PostgreSQL) memory
  llm/             provider protocol, OpenAI provider, mock and scripted providers, gateway
  infrastructure/  SQLAlchemy models, repositories, unit of work, Redis coordination, seed
  api/             FastAPI routes, schemas, dependencies, error mapping
  observability/   Prometheus metrics (structured logging is in core/logging.py)
  evaluations/     scenario harness, 12 scenarios, report runner
alembic/           migrations
frontend/          React console (design notes in frontend/DESIGN.md)
tests/             unit, integration, e2e, evaluations
docs/              architecture notes and ADRs
```

## Limitations

- **OpenAI checked with one sample.** The 12 scenarios ran against `gpt-4.1-mini` (12 of
  12 passed, one sample, no variance measured), and the console's delayed-orders example
  was run end to end with it (about $0.006 per run). One rule is met only because the
  engine enforces it: with the delay tool disabled the model still tries to open delay
  tickets, and validation refuses them.
- **The mock model is a rule-based stand-in.** It handles the instruction shapes of the
  demo and the scenarios, not arbitrary language.
- **Background runs live in the API process.** If the process dies mid-node, those runs
  are marked `FAILED` (`process_restarted`) at the next start instead of being resumed;
  runs waiting for approval do resume. A durable job queue is the next step for several
  API instances.
- **Authentication is API keys from the environment**, with roles. No identity provider,
  key rotation endpoint or tenant isolation.
- **Notifications are simulated** and recorded; nothing is sent.
- **Approvals are per action**; there is no batch approval.
- **No retention policy for executions**; only long-term memory expires.

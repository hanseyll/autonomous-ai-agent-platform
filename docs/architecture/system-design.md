# System design

## Purpose and scope

The platform runs one kind of agent: an operations assistant for orders and support
tickets. A person writes an instruction; the agent plans it, reads data through typed
tools, proposes changes, waits for a human where policy requires, applies approved changes
exactly once and reports what happened, with every fact backed by a tool result.

Out of scope: a chat product, free-form tools (shell, SQL, HTTP), multi-tenant isolation,
an identity provider.

## Components

```mermaid
flowchart TB
  subgraph Edge
    WEB[web: nginx + React console]
  end
  subgraph API process
    ROUTES[api/routes] --> SERVICE[agents/service.AgentService]
    SERVICE --> RUNNER[background tasks]
    RUNNER --> GRAPH[agents/orchestrator: LangGraph]
    GRAPH --> NODES[agents/nodes]
    NODES --> PLANNER[agents/planner]
    NODES --> EXEC[agents/executor.ToolExecutor]
    NODES --> GATEWAY[llm/gateway]
    GATEWAY --> PROVIDER{{OpenAI or mock}}
    EXEC --> POLICY[approvals/policy]
    EXEC --> REGISTRY[tools/registry]
    REGISTRY --> HANDLERS[tools/implementations]
    NODES --> MEMORY[memory/long_term]
  end
  HANDLERS --> UOW[infrastructure/repositories: UnitOfWork]
  SERVICE --> UOW
  UOW --> PG[(PostgreSQL)]
  SERVICE --> COORD[infrastructure/redis: Coordinator]
  COORD --> REDIS[(Redis)]
  WEB -->|/api| ROUTES
```

| Layer | Package | Depends on |
|---|---|---|
| Domain | `app/domain` | nothing but Pydantic: enums, entities, the delay rule, fingerprints, structured agent models, ports (Protocols), error hierarchy |
| Application | `app/agents`, `app/tools`, `app/approvals`, `app/memory` | domain and ports |
| Adapters | `app/infrastructure`, `app/llm`, `app/api`, `app/observability` | application and domain |
| Composition | `app/container.py`, `app/main.py` | everything; builds the object graph from settings |

The agent code never imports SQLAlchemy or the OpenAI SDK directly: it talks to a
`UnitOfWork`, an `LLMProvider` and a `Coordinator`. That is what lets the same graph run
against SQLite with a scripted model in unit tests and against PostgreSQL, Redis and
OpenAI in production.

## Data model

Business tables: `customers`, `orders`, `support_tickets` (with a unique nullable
`open_dedup_key` so only one open ticket exists per customer, order and category).

Agent tables:

| Table | Holds |
|---|---|
| `agent_executions` | instruction, status, stop reason, the principal's permission snapshot, the full persisted state (JSON), metrics, final summary, request idempotency key |
| `agent_execution_steps` | one row per node visit: node, sequence, summary, detail, duration |
| `agent_actions` | each proposed tool call: arguments, fingerprint, risk, status, error |
| `tool_executions` | each attempt to run a tool: idempotency key (unique), status, attempts, result, latency |
| `approval_requests` | pending or decided approvals bound to an action fingerprint, with expiry |
| `agent_memories` | long-term memory rows: scope, key, value, source execution, expiry |
| `audit_logs` | who did what: run created, approval decided, ticket created, notification sent, memory erased |

All timestamps are timezone-aware UTC (`UTCDateTime` type decorator). The schema is owned
by Alembic (`alembic/versions/0001_initial_schema.py`); the migration is tested up, down
and up again on PostgreSQL in CI.

## Concurrency and coordination

- A run is driven by one asyncio task at a time. Before driving it (start, approve,
  reject, cancel), the service takes a per-execution lock from the `Coordinator`
  (Redis `SET NX EX` with a random token; released with `WATCH`/`MULTI` only by its holder). Without Redis, an
  in-process coordinator provides the same interface for a single instance.
- Approval decisions are single-winner: `UPDATE ... WHERE status = 'PENDING'`. Two
  approvers clicking at once get one success and one conflict.
- Approval consumption is a second conditional update (`APPROVED → CONSUMED` bound to the
  fingerprint), so an approval can authorise exactly one execution of exactly those
  arguments.
- Tool idempotency keys and ticket dedup keys are unique constraints, so even two runs
  racing in different processes cannot create two tickets for the same delayed order.
- Rate limiting per principal (fixed window, `RATE_LIMIT_PER_MINUTE`) uses the same
  coordinator.

## Lifecycle of the process

At startup (`app/main.py` lifespan): configure logging, build the container, optionally
seed demo data (or refresh the demo orders' dates to today if present), mark runs that were `RUNNING`/`PENDING` when the previous process died as
`FAILED` with `process_restarted`, and purge expired memories. Runs in
`AWAITING_APPROVAL` are left alone: their state is complete in the database and they
resume on the next decision.

At shutdown: background tasks are cancelled and awaited, then the engine and Redis client
are closed.

## Observability

- **Logs.** `structlog` JSON lines with `request_id`, `execution_id`, node and tool
  names. A redaction processor masks API keys, bearer tokens, `sk-…` strings and e-mail
  addresses before anything is written.
- **Metrics.** Prometheus at `/metrics`: runs by status, run duration, run cost, LLM calls,
  latency, tokens and cost by model, tool calls and latency by tool and status, invalid
  actions by category, approval events. `/api/v1/metrics/summary` gives a JSON roll-up
  from the database for the console.
- **Trace.** Every node writes a step row; the console and `GET /api/v1/agent/executions/{id}/steps`
  show the full path a run took, including retries, validation failures and decisions.

## Deployment

`docker-compose.yml` runs PostgreSQL 17, Redis 7, a one-shot `migrate` job (migrations
plus seed), the API (non-root user, health check) and the web console (nginx serving the
built React app and proxying `/api`, with a CSP). CI (`.github/workflows/ci.yml`) runs
lint, strict mypy, the full test suite against PostgreSQL and Redis service containers,
the migration round trip, the evaluation report (uploaded as an artifact), the frontend
build and the Docker build.

The same image also runs as one web service (`render.yaml`): it carries the built console in
`/app/static`, FastAPI serves it after the API routes, and `scripts/start-web.sh` migrates
before starting. See [deployment](../deployment.md).

Scaling past one API instance needs Redis (already supported) and a durable job queue for
background runs (not built; see the README's limitations).

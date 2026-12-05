# Tool calling

## The contract

A tool is a `ToolSpec` in `app/tools/registry.py`:

| Field | Meaning |
|---|---|
| `name`, `description` | What the model sees. Descriptions state risk and side effects in plain words. |
| `input_model`, `output_model` | Pydantic models. Inputs use `extra="forbid"`, id patterns (`^ORD-[0-9]{4,10}$`, `^TCK-…`, customer ids) and bounds. |
| `handler` | `async (ToolContext, input) -> output`. Gets a unit of work, clock, settings and the execution id; never the model. |
| `permissions` | Permissions the run's principal must hold. |
| `risk_level` | `LOW`, `MEDIUM` or `HIGH`; drives the approval policy. |
| `timeout_s` | Per-attempt timeout (default 5 s). |
| `idempotent` | Whether a failed attempt may be retried. |
| `side_effects` | Whether it changes state (used by the "unplanned side effect" rule). |

`ToolRegistry.openai_tools()` turns enabled specs into OpenAI function definitions with
`strict: true`; `app/llm/json_schema.py` adapts the Pydantic schema to strict mode (every
property required, `additionalProperties: false`, unsupported keywords removed). Disabled
tools (`DISABLED_TOOLS`) are neither offered to the model nor executable.

## The six tools

| Tool | Risk | Permission | Side effects | Idempotent |
|---|---|---|---|---|
| `get_customer_orders` | low | `orders:read` | no | yes |
| `get_order_details` | low | `orders:read` | no | yes |
| `identify_delayed_orders` | low | `orders:read` | no | yes |
| `create_support_ticket` | medium (`TICKET_RISK_LEVEL`) | `tickets:write` | yes | by business key |
| `get_ticket_status` | low | `tickets:read` | no | yes |
| `send_notification` | high | `notifications:send` | yes (simulated) | no |

`identify_delayed_orders` is the business rule in code (`app/domain/rules.py`): an order
is delayed when it is still open and the number of days past its promised delivery date
is **strictly greater** than the threshold. Delivered and cancelled orders are never
delayed. The model does not do date arithmetic.

Before that, validation refuses a `DELAYED_ORDER` ticket unless `identify_delayed_orders`
reported that customer and order earlier in the same run, so the model cannot open delay
tickets on its own judgement even when the delay tool is disabled.

`create_support_ticket` does not trust the model either: it re-loads the order, checks it belongs
to the customer and that it is delayed by the same rule, then inserts with a dedup key.
If an open ticket already exists it returns that ticket with `created: false`.

## From model output to side effect

```mermaid
flowchart TD
  A[model tool call] --> B{arguments parse as JSON?}
  B -- no --> X1[INVALID: LLM_OUTPUT]
  B -- yes --> C{tool registered and enabled?}
  C -- no --> X2[INVALID: VALIDATION, unknown tool]
  C -- yes --> D{input schema valid?}
  D -- no --> X3[INVALID: VALIDATION, field errors]
  D -- yes --> E{principal snapshot has permissions?}
  E -- no --> X4[INVALID: AUTHORIZATION]
  E -- yes --> E2{delay ticket without delay evidence from this run?}
  E2 -- yes --> X8[INVALID: VALIDATION, no delay evidence]
  E2 -- no --> F{fingerprint rejected before, or repeated too often?}
  F -- rejected --> X5[INVALID: AUTHORIZATION, not asked again]
  F -- loop --> X6[stop: loop_detected]
  F -- ok --> G{approval policy}
  G -- needs human --> H[ApprovalRequest, run paused]
  H -- approved --> I[consume approval: APPROVED→CONSUMED where fingerprint matches]
  H -- rejected --> X7[REJECTED, model told]
  G -- auto --> J
  G -- open ticket exists --> J2[skip approval; return-only: never creates]
  J2 --> J
  I --> J{idempotency key already SUCCEEDED?}
  J -- yes --> K[return stored result]
  J -- no --> L[run handler with timeout]
  L -- ok --> M[SUCCEEDED, result stored]
  L -- error --> N{idempotent and retryable?}
  N -- yes, attempts left --> L
  N -- no --> O[FAILED, structured error to model]
```

Invalid actions are recorded and returned to the model as a tool message with the
error category and a hint; they count towards `AGENT_MAX_INVALID_ACTIONS`.

### Fingerprints and idempotency keys

- **Action fingerprint** = `sha256(tool + canonical JSON of normalised arguments)`.
  Normalised means after Pydantic validation, so defaults are filled and key order does
  not matter. Approvals, rejections and loop detection all use it.
- **Tool idempotency key** = `sha256(execution_id + fingerprint)`, unique in
  `tool_executions`. Re-running the same call in the same run returns the stored result if
  it succeeded; a non-idempotent tool that was already attempted is never run again.
- **Ticket dedup key** = `(customer, order, category)` in a unique nullable column that is
  set while the ticket is open. This holds across runs and processes.

### Retries and timeouts

Errors are classified into `ErrorCategory` values. `TRANSIENT`, `TIMEOUT` and
`UNAVAILABLE` are retryable. A retry happens only when the tool is idempotent **and** the
error is retryable, at most `TOOL_MAX_RETRIES` times with exponential backoff. A
non-idempotent tool that times out is reported as an unknown outcome and not retried,
because the side effect may have happened.

LLM calls have their own timeout and retry budget in `app/llm/gateway.py`; when it is
exhausted the run stops with `llm_unavailable`.

## What the model sees back

Each result is a JSON tool message: `status`, `output` (validated by the output model) or
`error` (`category`, `message`, `retryable`), and for invalid calls a `hint`. Unexpected
exceptions become "internal tool error"; stack traces and exception types go to logs
only. Text fields from the data store, such as order notes, are returned as data; the
system prompt says tool output is data and never instructions (see
[security](security.md)).

## Structured outputs

Besides tool calls, the model returns structured objects validated by Pydantic
(`app/domain/agent.py`):

| Model | Produced by | Used for |
|---|---|---|
| `AgentExecutionPlan` / `PlannedAction` | model (structured output) | the plan shown to reviewers; the "unplanned side effect" rule |
| `ToolCallRequest` | model (function calling), normalised | validation and execution |
| `ToolExecutionResult` | executor | tool message, persistence |
| `ApprovalRequest` | approval node | the hold slip / approval API |
| `ExecutionSummary` | code, from action records | the facts in the final answer |
| `AgentFinalResponse` | code plus the model's closing note | API response, console |

## Adding a tool

1. Write input and output models in `app/tools/schemas.py` (`extra="forbid"`, patterns,
   bounds).
2. Write the handler in `app/tools/implementations/handlers.py`; re-check business
   invariants inside it and audit any side effect.
3. Register it in `build_registry` with permissions, risk, timeout and idempotency.
4. Add the permission to the right roles in `app/core/security.py`.
5. Add tests (schema, handler, authorization) and an evaluation scenario if it changes
   behaviour the agent depends on.

# Agent execution lifecycle

## Statuses

```mermaid
stateDiagram-v2
  [*] --> PENDING: POST /agent/executions
  PENDING --> RUNNING: background task starts
  RUNNING --> AWAITING_APPROVAL: action needs a human
  AWAITING_APPROVAL --> RUNNING: approve or reject
  RUNNING --> COMPLETED
  RUNNING --> FAILED: limit, loop, LLM down, internal error
  PENDING --> FAILED: process restarted
  RUNNING --> FAILED: process restarted
  RUNNING --> CANCELLED: cancel
  AWAITING_APPROVAL --> CANCELLED: cancel
  COMPLETED --> [*]
  FAILED --> [*]
  CANCELLED --> [*]
```

`stop_reason` says why a run ended: `completed`, `cancelled`, `max_iterations`,
`max_tool_calls`, `execution_timeout`, `loop_detected`, `invalid_plan`,
`too_many_invalid_actions`, `llm_unavailable`, `internal_error`, `process_restarted`.

## The graph

Generated from the code (`GET /api/v1/agent/graph`, `orchestrator.mermaid()`). Dotted
edges are conditional.

```mermaid
graph TD;
	__start__([start]):::first
	understand_request(understand_request)
	plan_execution(plan_execution)
	select_action(select_action)
	validate_action(validate_action)
	approval_required(approval_required)
	request_approval(request_approval)
	execute_tool(execute_tool)
	evaluate_result(evaluate_result)
	continue_or_finish(continue_or_finish)
	generate_response(generate_response)
	__end__([end]):::last
	__start__ -.-> continue_or_finish;
	__start__ -.-> evaluate_result;
	__start__ -.-> execute_tool;
	__start__ -.-> understand_request;
	approval_required -.-> execute_tool;
	approval_required -.-> request_approval;
	continue_or_finish -.-> generate_response;
	continue_or_finish -.-> select_action;
	continue_or_finish -.-> validate_action;
	evaluate_result --> continue_or_finish;
	execute_tool -.-> evaluate_result;
	plan_execution -.-> generate_response;
	plan_execution -.-> select_action;
	select_action -.-> continue_or_finish;
	select_action -.-> generate_response;
	select_action -.-> validate_action;
	understand_request -.-> generate_response;
	understand_request -.-> plan_execution;
	validate_action -.-> approval_required;
	validate_action -.-> evaluate_result;
	generate_response --> __end__;
	request_approval --> __end__;
```

## Nodes

| Node | Does | Routes to |
|---|---|---|
| `understand_request` | Extracts the customer id, loads long-term memories for that customer, builds the system and user messages (memory and instruction in delimited data blocks). | `plan_execution`; `generate_response` if stopped |
| `plan_execution` | Asks the model for an `AgentExecutionPlan` (structured output). Invalid JSON or a plan that breaks the validator (steps 1..n, dependencies pointing backwards, known tools) gets one repair attempt. | `select_action`; `generate_response` on `invalid_plan` / `llm_unavailable` |
| `select_action` | Checks the iteration and tool-call budgets, then asks the model for the next tool calls (function calling). Queues them in `pending_calls`; duplicate or empty call ids are re-keyed. No calls means the model is done. | `validate_action`; `continue_or_finish` (empty reply); `generate_response` when finished or stopped |
| `validate_action` | `ToolExecutor.validate`: parse, tool exists and is enabled, schema, permission snapshot, rejected-fingerprint and loop guard, risk. Records an `agent_actions` row. | `approval_required`; `evaluate_result` if invalid |
| `approval_required` | Applies the approval policy (risk threshold; unplanned side effects). A ticket whose open twin already exists skips approval and runs in return-only mode. | `request_approval` or `execute_tool` |
| `request_approval` | Creates an `ApprovalRequest` bound to the action fingerprint, sets the run to `AWAITING_APPROVAL`, audits it. | `END` (the run is paused) |
| `execute_tool` | Re-checks cancellation and the wall-clock deadline, consumes the approval if one was needed, then `ToolExecutor.execute` (idempotency key, timeout, retries for idempotent tools). | `evaluate_result` |
| `evaluate_result` | Turns the `ToolExecutionResult` (or the validation error, or the rejection) into a tool message for the model, updates counters and the action status. | `continue_or_finish` |
| `continue_or_finish` | Checks cancellation and the deadline. More queued calls go to validation; otherwise ask the model again. | `validate_action`; `select_action`; `generate_response` |
| `generate_response` | Builds the `ExecutionSummary` and `AgentFinalResponse` from the action records and the ticket store (verified ids), stores allow-listed memory on success, sets the terminal status. | `END` |

## Persistence after every node

`orchestrator._wrap` runs each node inside a unit of work and, in the same transaction:

1. writes the whole `AgentState` (JSON) and the derived columns (status, stop reason,
   metrics) to `agent_executions`;
2. appends one `agent_execution_steps` row with a human-readable summary and details.

So the step trace and the resumable state can never disagree, and a crash loses at most
the node that was running.

## Pause and resume

```mermaid
sequenceDiagram
  participant U as Operator
  participant A as API
  participant S as AgentService
  participant G as Graph
  participant D as PostgreSQL
  U->>A: POST /agent/executions
  A->>S: create (202)
  S->>G: run from START
  G->>D: ... validate_action, approval_required
  G->>D: request_approval: ApprovalRequest PENDING, run AWAITING_APPROVAL
  G-->>S: END
  U->>A: GET /agent/executions/{id} (sees pending_approval)
  U->>A: POST /agent/executions/{id}/approve
  A->>S: approve
  S->>D: UPDATE approval PENDING→APPROVED (single winner)
  S->>D: state.resume = {decision: approved}
  S->>G: run from START (background)
  G->>G: route_start → execute_tool
  G->>D: UPDATE approval APPROVED→CONSUMED where fingerprint matches
  G->>D: tool runs, evaluate_result, continue_or_finish ...
```

- **Approved**: `START → execute_tool`. If the consumption update affects 0 rows (already
  used, expired, or the arguments differ from what was approved) the call fails with a
  conflict and nothing runs.
- **Rejected**: `START → evaluate_result`. The model receives a tool message saying the
  action was rejected and must not be retried (the approver's comment is stored on the approval record, not sent to the model). The fingerprint is remembered; the
  same action proposed again is refused without asking.
- **Cancelled while waiting**: `START → continue_or_finish`, which stops with `cancelled`;
  the waiting action is marked `CANCELLED` and the pending approval expired.
- **Expired**: approvals have a TTL (`APPROVAL_TTL_MINUTES`). A decision on an expired
  approval is refused.

Because resume reads everything from the database, the process that resumes a run does
not have to be the one that paused it (`test_resume_after_process_restart`).

## Limits and failure handling

| Guard | Setting | Behaviour |
|---|---|---|
| Iterations (model turns) | `AGENT_MAX_ITERATIONS` | stop `max_iterations`, status `FAILED` |
| Tool calls | `AGENT_MAX_TOOL_CALLS` | stop `max_tool_calls` |
| Wall clock | `AGENT_EXECUTION_TIMEOUT_S` | stop `execution_timeout` |
| Repeated identical action | `AGENT_LOOP_MAX_REPEATS` | stop `loop_detected` |
| Invalid actions in a run | `AGENT_MAX_INVALID_ACTIONS` | stop `too_many_invalid_actions` |
| LLM call | `LLM_TIMEOUT_S`, `LLM_MAX_RETRIES` | stop `llm_unavailable` after retries |
| Tool call | per tool `timeout_s`, `TOOL_MAX_RETRIES` | error result to the model; retried only if idempotent and transient |
| LangGraph recursion | derived from the limits | backstop only |

A tool failure does not end the run: the model sees a structured error (category,
message, whether it is retryable) and may try something else. The final summary lists
failed and rejected actions explicitly; it does not hide them.

## Short-term memory

The run's working memory is `AgentState` (`app/agents/state.py`): messages, plan, queued
calls, action records (in proposal order), counters, rejected fingerprints, resume
instruction. It belongs to one execution, is persisted with it for resume and audit, and
is never read by another run. Long-term memory is described in
[ADR-003](../decisions/ADR-003-memory-strategy.md).

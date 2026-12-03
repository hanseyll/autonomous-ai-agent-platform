# ADR-001: Agent orchestration with an explicit LangGraph state machine

- Status: accepted
- Date: 2026-12-03

## Context

The agent must plan, call tools, stop for human approval, resume later (possibly in another
process), and leave a complete trace. Reviewers must be able to see the control flow, not
infer it from a framework's internal loop.

Options considered:

1. A prebuilt ReAct agent (LangChain `create_agent` / LangGraph prebuilt). Little code, but
   the tool loop, retries and interrupts are inside the framework; validation, approval
   binding and idempotency would have to be bolted on around it.
2. A hand-written `while` loop. Fully visible, but resumability, routing and the graph
   picture are all ad hoc.
3. An explicit LangGraph `StateGraph` whose nodes are our own functions, with conditional
   edges for every decision, and persistence handled by us.

## Decision

Option 3. `app/agents/orchestrator.py` builds a graph with ten nodes
(`understand_request`, `plan_execution`, `select_action`, `validate_action`,
`approval_required`, `request_approval`, `execute_tool`, `evaluate_result`,
`continue_or_finish`, `generate_response`) and pure routing functions. LangGraph supplies
the state machine and the recursion limit; everything that matters for safety (argument
validation, permissions, approval, retries, idempotency) is our code in
`app/agents/executor.py` and `app/agents/nodes/`.

**Persistence and interrupt/resume are ours, not a LangGraph checkpointer.** After every
node, a wrapper writes the full state (a JSON TypedDict) and one `agent_execution_steps`
row in the same transaction. `request_approval` routes to `END` with the execution in
`AWAITING_APPROVAL`. The approve/reject API records the decision inside the persisted state
and re-invokes the graph; a router on `START` sends it to `execute_tool` (approved),
`evaluate_result` (rejected) or `continue_or_finish` (cancelled).

Why not `langgraph-checkpoint-postgres` + `interrupt()`: it would put the resumable state in
a second set of tables, behind a second driver (psycopg), while the approval record, the
audit log and the tool executions live in ours. Keeping one store means one transaction can
record "approval requested" and "execution paused", and the approval endpoint can check and
change both atomically. Trade-off: we wrote ~60 lines of persistence and routing that the
checkpointer would have given us, and we do not get LangGraph's time-travel tooling.

## One agent, not several

A single agent with six tools covers the use case: the steps are sequential and share one
context (the customer's orders). Multi-agent would add hand-offs, more prompts, more LLM
calls and more places to lose authorization context, for no gain here.

Multi-agent would be justified when:
- sub-tasks need different tool sets *and* different permission scopes (for example a
  read-only research agent feeding a write-capable executor, so a prompt injection in
  retrieved text can never reach a write tool);
- independent sub-tasks can run in parallel and their latency matters;
- the tool catalogue grows past what one model can choose from reliably (dozens of tools),
  and a router plus specialist agents measurably improves tool-selection accuracy in the
  evaluation suite.

## Consequences

- The graph is drawable (`GET /api/v1/agent/graph` returns Mermaid) and testable: routing
  functions are unit-tested without an LLM.
- A run survives a process restart while waiting for approval (integration test
  `test_resume_after_process_restart`).
- Runs that were *mid-node* when a process died are not resumed automatically; they are
  marked `FAILED` with `process_restarted` at startup, because blindly re-running could
  repeat work. Idempotency keys make a manual re-run safe.

# ADR-002: Tool execution security

- Status: accepted
- Date: 2026-12-03

## Context

The model proposes actions; some change business data (tickets) or reach customers
(notifications). Model output and tool output (order notes from another system) are
untrusted. A wrong or injected action must be impossible to execute, not merely unlikely.

## Decision

Every proposed call goes through one path, `ToolExecutor` (`app/agents/executor.py`):

1. **Parse**: argument JSON that does not parse becomes an `INVALID` action; nothing runs.
2. **Name**: the tool must exist in the registry and be enabled. There are no generic tools
   (no shell, SQL, HTTP or code execution), so the model's reachable surface is exactly six
   typed functions.
3. **Schema**: Pydantic input models with `extra="forbid"`, patterns for ids
   (`^ORD-[0-9]{4,10}$`, ...), bounds for numbers. Defaults are filled in and the
   normalized arguments are what get fingerprinted, approved and executed.
4. **Authorization**: the tool's required permissions are checked against the permission
   snapshot of the *human* who started the execution. That snapshot lives outside the
   model's reach; nothing the model says can change it.
5. **Rejection and loop guard**: an action fingerprint (tool + canonical arguments) that a
   human rejected is refused without asking again; the same fingerprint proposed more than
   `AGENT_LOOP_MAX_REPEATS` times stops the run (`loop_detected`).
6. **Approval policy** (`app/approvals/policy.py`): risk ≥ `APPROVAL_MIN_RISK` needs a human;
   a side-effecting tool that was not in the plan also needs a human. Reads are `LOW`,
   ticket creation is `MEDIUM` or `HIGH` by `TICKET_RISK_LEVEL`, notifications are `HIGH`.
   Exception: if an open ticket already exists for the same customer, order and category,
   the call can only return it, so no approval is asked for. It then runs in return-only
   mode (`ToolContext.may_create=False`): if the ticket was closed in between, the handler
   refuses with a conflict instead of creating one without approval.
7. **Approval consumption**: before the handler runs, the approval is moved
   `APPROVED → CONSUMED` by a conditional `UPDATE ... WHERE status='APPROVED' AND
   action_fingerprint=:fp`. If the row count is 0 (already used, rejected, expired, or
   arguments changed) the call fails with a conflict. This is what prevents replay.
8. **Idempotency**: each call has a key `sha256(execution_id, tool, canonical args)`
   stored with a unique constraint. A succeeded key returns the stored result instead of
   running again; a non-idempotent tool that was already attempted is never repeated.
   `create_support_ticket` is additionally idempotent at the business level: one open ticket
   per (customer, order, category), enforced by a unique `open_dedup_key` column, so even
   two concurrent executions cannot create a duplicate.
9. **Retries**: only when the tool is idempotent *and* the error is classified as
   transient/timeout/unavailable, with exponential backoff, at most `TOOL_MAX_RETRIES`.
   A non-idempotent tool that times out is reported as "outcome unknown" and not retried.
10. **Timeouts**: per tool (`timeout_s`), per LLM call, and a wall-clock deadline per run.
11. **Business invariants inside handlers**: the ticket handler re-checks that the order
    belongs to the customer and that it is *actually* delayed by the deterministic rule,
    regardless of what the model claims. Before that, validation requires delay evidence:
    a `DELAYED_ORDER` ticket is refused unless `identify_delayed_orders` reported that
    customer and order earlier in the same run (added after the OpenAI evaluation showed
    a prompt rule alone was ignored).
12. **Error hygiene**: unexpected exceptions reach the model as "internal tool error";
    types go to logs; arguments and outputs are redacted before persistence.

## Consequences

- An injected instruction in order notes can at most make the model *propose* an action;
  the test `s07` shows such a proposal being refused for lack of permission, and any
  permitted side effect would still stop at a human.
- Approvals are per action. Two delayed orders mean two approvals. Batch approval is a
  possible extension (approve a set of fingerprints at once) but is not built.
- The permission model is role-based with API keys from the environment; there is no
  identity provider integration.

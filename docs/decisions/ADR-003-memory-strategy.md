# ADR-003: Memory strategy

- Status: accepted
- Date: 2026-12-03

## Context

The agent needs working memory within a run and may benefit from remembering facts
between runs (for example, "the last delay check for customer 1234 found ORD-1001 and
ORD-1002"). Memory is also a privacy and prompt-injection surface: anything stored is later
fed back to the model.

## Decision

**Short-term memory** is the execution state (`app/agents/state.py`): messages, plan,
queued calls, action records, counters. It lives for one execution, is persisted after
every node for resume and audit, and is never shared across executions.

**Long-term memory** is the `agent_memories` table, accessed only through
`LongTermMemory` (`app/memory/long_term.py`), with explicit rules:

| Operation | Rule |
|---|---|
| Store | Only at the end of a `COMPLETED` run, only keys in an allow-list (today: `last_delay_check`), only values derived from deterministic tool output (dates, thresholds, order and ticket ids). Never the instruction text, model text, order notes, e-mail addresses or other PII. |
| Retrieve | At `understand_request`, active memories for the customer named in the instruction. They are passed inside a `<memory>` block that the system prompt marks as data, possibly stale. |
| Update | Upsert on `(scope, key)`: newer facts replace older ones and restart the expiry. |
| Delete | `DELETE /api/v1/memory/{scope}` (requires `memory:manage`, audited), and automatic expiry after `MEMORY_RETENTION_DAYS` (default 30). Expired rows are invisible immediately and purged at startup (`purge_expired`). |

Memory never feeds decisions directly: the delay rule always re-reads the order store. A
stale or poisoned memory can mislead the model's narrative, but not what tools return or
what the summary reports.

## Consequences

- No vector store or semantic memory: there is no use case for it yet, and it would widen
  the injection surface. If added, it should keep the same allow-list and provenance
  (`source_execution_id`) rules.
- Execution state (including tool outputs such as order notes) is retained with the
  execution for audit. There is no automatic retention policy for executions yet; this is
  listed as future work.

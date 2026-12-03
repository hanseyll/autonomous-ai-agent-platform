import { useCallback, useEffect, useRef, useState } from "react";
import {
  type Approval,
  type Execution,
  type ExecutionListItem,
  type Step,
  ApiError,
  api,
  getKey,
  isTerminal,
  setKey,
} from "./api";

const EXAMPLE =
  "Check all pending orders for customer 1234, identify those delayed by more than five days, create a support ticket for each delayed order, and summarize the results.";

const STATUS_LABEL: Record<string, string> = {
  PENDING: "Queued",
  RUNNING: "Running",
  AWAITING_APPROVAL: "Waiting for approval",
  COMPLETED: "Completed",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
  SUCCEEDED: "Succeeded",
  PLANNED: "Planned",
  INVALID: "Rejected by validation",
  REJECTED: "Rejected by reviewer",
  APPROVED: "Approved",
  EXECUTED: "Executed",
  CONSUMED: "Approved and used",
  EXPIRED: "Expired",
};

function tone(status: string): string {
  if (["COMPLETED", "SUCCEEDED", "CONSUMED", "APPROVED", "ok"].includes(status)) return "ok";
  if (["AWAITING_APPROVAL", "awaiting_approval", "PENDING"].includes(status)) return "hold";
  if (["FAILED", "REJECTED", "INVALID", "failed", "invalid", "rejected"].includes(status))
    return "bad";
  return "neutral";
}

function StatusLabel({ status }: { status: string }) {
  return (
    <span className={`status status-${tone(status)}`}>
      <span className="dot" aria-hidden="true" />
      {STATUS_LABEL[status] ?? status.replaceAll("_", " ").toLowerCase()}
    </span>
  );
}

const time = (iso: string) =>
  new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const dateTime = (iso: string) =>
  new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
const json = (v: unknown) => JSON.stringify(v, null, 2);

function errorText(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.status === 401) return "The API key was not accepted. Check it and save it again.";
    if (e.status === 403) return `${e.message}. Use a key with the right role.`;
    if (e.status === 409) return `${e.message}. Reload the run to see its current state.`;
    if (e.status === 429) return "Too many runs started in the last minute. Wait and try again.";
    return e.message;
  }
  return "Could not reach the API. Check that it is running and try again.";
}

// ------------------------------------------------------------------------- key form
function KeyForm({ hasKey, onSaved }: { hasKey: boolean; onSaved: () => void }) {
  const [editing, setEditing] = useState(!hasKey);
  const [value, setValue] = useState("");
  if (!editing) {
    return (
      <div className="key-set">
        <span className="meta">API key saved for this tab</span>
        <button type="button" className="btn-text" onClick={() => setEditing(true)}>
          Change key
        </button>
      </div>
    );
  }
  return (
    <form
      className="key-form"
      onSubmit={(e) => {
        e.preventDefault();
        setKey(value.trim());
        setValue("");
        setEditing(false);
        onSaved();
      }}
    >
      <label htmlFor="api-key">API key</label>
      <input
        id="api-key"
        type="password"
        autoComplete="off"
        value={value}
        onChange={(e) => setValue(e.target.value)}
      />
      <button type="submit" className="btn-secondary" disabled={!value.trim()}>
        Save key
      </button>
    </form>
  );
}

// ---------------------------------------------------------------------- hold slip
function HoldSlip({
  approval,
  onDecide,
  busy,
}: {
  approval: Approval;
  onDecide: (d: "approve" | "reject", comment: string) => void;
  busy: string | null;
}) {
  const [comment, setComment] = useState("");
  return (
    <section className="slip" id="hold-slip" aria-labelledby="slip-title" tabIndex={-1}>
      <div className="slip-head">
        <h3 id="slip-title">Run paused before a {approval.risk_level.toLowerCase()} risk action</h3>
        <StatusLabel status="AWAITING_APPROVAL" />
      </div>
      <p className="slip-reason">
        The agent wants to run <code>{approval.tool}</code>. Reason for review: {approval.reason}.
        Approving runs exactly these arguments once; changed arguments need a new approval.
      </p>
      <pre className="code" aria-label="Arguments to approve">
        {json(approval.arguments)}
      </pre>
      <label htmlFor="decision-comment">Comment (optional)</label>
      <input
        id="decision-comment"
        value={comment}
        maxLength={1000}
        onChange={(e) => setComment(e.target.value)}
      />
      <div className="actions">
        <button
          type="button"
          className="btn-primary"
          disabled={busy !== null}
          onClick={() => onDecide("approve", comment)}
        >
          {busy === "approve" ? "Approving…" : "Approve and continue"}
        </button>
        <button
          type="button"
          className="btn-secondary"
          disabled={busy !== null}
          onClick={() => onDecide("reject", comment)}
        >
          {busy === "reject" ? "Rejecting…" : "Reject action"}
        </button>
        <span className="meta">
          Requested by {approval.requested_by}, expires {dateTime(approval.expires_at)}
        </span>
      </div>
    </section>
  );
}

// ------------------------------------------------------------------------ run sheet
function RunSheet({
  run,
  steps,
  onDecide,
  onCancel,
  busy,
}: {
  run: Execution;
  steps: Step[];
  onDecide: (d: "approve" | "reject", comment: string) => void;
  onCancel: () => void;
  busy: string | null;
}) {
  const m = run.metrics;
  const final = run.final_response;
  return (
    <article className="sheet" aria-labelledby="run-title">
      <header className="sheet-head">
        <div className="sheet-title-row">
          <h2 id="run-title">Run</h2>
          <StatusLabel status={run.status} />
          {!isTerminal(run.status) && (
            <button type="button" className="btn-text" onClick={onCancel} disabled={busy !== null}>
              {busy === "cancel" ? "Cancelling…" : "Cancel run"}
            </button>
          )}
        </div>
        <blockquote className="instruction">{run.instruction}</blockquote>
        <dl className="figures">
          <div><dt>Iterations</dt><dd>{m.iterations}</dd></div>
          <div><dt>LLM calls</dt><dd>{m.llm_calls}</dd></div>
          <div><dt>Tool calls</dt><dd>{m.tool_calls}</dd></div>
          <div><dt>Tokens</dt><dd>{(m.prompt_tokens + m.completion_tokens).toLocaleString()}</dd></div>
          <div><dt>Est. cost</dt><dd>${m.estimated_cost_usd.toFixed(4)}</dd></div>
          <div><dt>Duration</dt><dd>{run.finished_at ? `${(m.duration_ms / 1000).toFixed(2)} s` : "—"}</dd></div>
        </dl>
        <p className="meta mono">
          {run.id} · {run.llm_provider}/{run.model} · started by {run.created_by} ·{" "}
          {dateTime(run.created_at)}
          {run.stop_reason ? ` · stop reason: ${run.stop_reason}` : ""}
        </p>
        {run.pending_approval && (
          <p className="jump">
            Waiting for your decision. <a href="#hold-slip">Go to the paused action</a>
          </p>
        )}
      </header>

      {final && (
        <section className="summary" aria-labelledby="summary-title">
          <h3 id="summary-title">Result</h3>
          <p>{final.summary}</p>
          {final.warnings.length > 0 && (
            <ul className="warnings">
              {final.warnings.map((w) => (
                <li key={w}>{w}</li>
              ))}
            </ul>
          )}
          {final.model_summary && (
            <p className="meta">
              Model's closing note (not used as a source of facts): {final.model_summary}
            </p>
          )}
        </section>
      )}

      <div className="sheet-body">
        <section className="log" aria-labelledby="log-title">
          <h3 id="log-title">Execution log</h3>
          {steps.length === 0 ? (
            <p className="meta">No steps recorded yet.</p>
          ) : (
            <ol className="log-rows">
              {steps.map((s) => (
                <li key={s.sequence} className={`log-row row-${tone(s.status)}`}>
                  <span className="log-margin mono">
                    {time(s.started_at)}
                    <br />
                    {s.node}
                  </span>
                  <span className="log-text">{s.summary}</span>
                </li>
              ))}
            </ol>
          )}
          {run.pending_approval && (
            <HoldSlip approval={run.pending_approval} onDecide={onDecide} busy={busy} />
          )}
        </section>

        <aside className="margin" aria-labelledby="plan-title">
          <h3 id="plan-title">Plan</h3>
          {run.plan ? (
            <ol className="plan">
              {run.plan.actions.map((a) => (
                <li key={a.step}>
                  <code>{a.tool}</code>
                  {a.repeat_for_each && <span className="meta"> · per item</span>}
                  <p className="meta">{a.purpose}</p>
                </li>
              ))}
            </ol>
          ) : (
            <p className="meta">The plan appears here once the model has produced one.</p>
          )}
        </aside>
      </div>

      <section className="calls" aria-labelledby="calls-title">
        <h3 id="calls-title">Tool calls</h3>
        {run.actions.length === 0 ? (
          <p className="meta">No tool calls proposed yet.</p>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th scope="col">Tool</th>
                  <th scope="col">Status</th>
                  <th scope="col">Risk</th>
                  <th scope="col">Arguments and result</th>
                </tr>
              </thead>
              <tbody>
                {run.actions.map((a) => (
                  <tr key={a.call_id}>
                    <td><code>{a.tool}</code></td>
                    <td>
                      <StatusLabel status={a.status} />
                      {a.verified && <span className="meta"> · verified in store</span>}
                    </td>
                    <td className="mono">{a.risk_level?.toLowerCase() ?? "—"}</td>
                    <td>
                      <details>
                        <summary className="mono">{json(a.arguments).replaceAll("\n", " ").slice(0, 80)}</summary>
                        <pre className="code">{json(a.arguments)}</pre>
                        {a.error && <p className="error-text">{a.error.category.toLowerCase()}: {a.error.message}</p>}
                        {a.output && <pre className="code">{json(a.output)}</pre>}
                      </details>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </article>
  );
}

// ------------------------------------------------------------------------------ app
export default function App() {
  const [hasKey, setHasKey] = useState(Boolean(getKey()));
  const [history, setHistory] = useState<ExecutionListItem[] | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [run, setRun] = useState<Execution | null>(null);
  const [steps, setSteps] = useState<Step[]>([]);
  const [instruction, setInstruction] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ kind: "ok" | "error"; text: string } | null>(null);
  const timer = useRef<number | undefined>(undefined);
  const [pollNonce, setPollNonce] = useState(0);

  const loadHistory = useCallback(async () => {
    try {
      setHistory((await api.list()).items);
    } catch (e) {
      setNotice({ kind: "error", text: errorText(e) });
    }
  }, []);

  const loadRun = useCallback(async (id: string) => {
    try {
      const [r, s] = await Promise.all([api.get(id), api.steps(id)]);
      setRun(r);
      setSteps(s.items);
      return r;
    } catch (e) {
      setNotice({ kind: "error", text: errorText(e) });
      return null;
    }
  }, []);

  useEffect(() => {
    if (hasKey) void loadHistory();
  }, [hasKey, loadHistory]);

  // Poll the selected run while it is not finished (no push channel; see DESIGN.md).
  useEffect(() => {
    window.clearTimeout(timer.current);
    if (!selected || !hasKey) return;
    let stopped = false;
    const tick = async () => {
      const r = await loadRun(selected);
      if (stopped) return;
      if (r && !isTerminal(r.status) && r.status !== "AWAITING_APPROVAL") {
        timer.current = window.setTimeout(tick, 1000);
      } else {
        void loadHistory();
      }
    };
    void tick();
    return () => {
      stopped = true;
      window.clearTimeout(timer.current);
    };
  }, [selected, hasKey, loadRun, loadHistory, pollNonce]);

  // Restart the polling loop (after approve/reject/cancel the run moves again).
  const refreshSelected = () => setPollNonce((n) => n + 1);

  const start = async () => {
    setBusy("create");
    setNotice(null);
    try {
      const r = await api.create(instruction.trim());
      setInstruction("");
      setSelected(r.id);
      setNotice({ kind: "ok", text: "Run started." });
      void loadHistory();
    } catch (e) {
      setNotice({ kind: "error", text: errorText(e) });
    } finally {
      setBusy(null);
    }
  };

  const decide = async (d: "approve" | "reject", comment: string) => {
    if (!run?.pending_approval) return;
    setBusy(d);
    setNotice(null);
    try {
      await api.decide(run.id, d, run.pending_approval.id, comment);
      setNotice({
        kind: "ok",
        text: d === "approve" ? "Approved. The run continued." : "Rejected. The action was not run.",
      });
      refreshSelected();
    } catch (e) {
      setNotice({ kind: "error", text: errorText(e) });
    } finally {
      setBusy(null);
    }
  };

  const cancel = async () => {
    if (!run) return;
    setBusy("cancel");
    try {
      await api.cancel(run.id);
      setNotice({ kind: "ok", text: "Cancellation requested." });
      refreshSelected();
    } catch (e) {
      setNotice({ kind: "error", text: errorText(e) });
    } finally {
      setBusy(null);
    }
  };

  const slipVisible = Boolean(run?.pending_approval);

  return (
    <>
      <header className="topbar">
        <div className="brand">
          <img src="/favicon.svg" alt="" width="20" height="20" />
          <span>Agent run console</span>
        </div>
        <KeyForm
          hasKey={hasKey}
          onSaved={() => {
            setHasKey(Boolean(getKey()));
            setNotice(null);
          }}
        />
      </header>

      <div className="layout">
        <nav className="history" aria-labelledby="history-title">
          <div className="history-head">
            <h2 id="history-title">Runs</h2>
            {hasKey && (
              <button type="button" className="btn-text" onClick={() => void loadHistory()}>
                Refresh
              </button>
            )}
          </div>
          {!hasKey ? (
            <p className="meta">Save an API key to load runs. The README lists the local demo keys.</p>
          ) : history === null ? (
            <p className="meta">Loading runs…</p>
          ) : history.length === 0 ? (
            <p className="meta">No runs yet. Write an instruction and run it.</p>
          ) : (
            <ul className="history-list">
              {history.map((h) => (
                <li key={h.id}>
                  <button
                    type="button"
                    className={`history-item${h.id === selected ? " is-selected" : ""}`}
                    aria-current={h.id === selected ? "true" : undefined}
                    onClick={() => {
                      setNotice(null);
                      setSelected(h.id);
                    }}
                  >
                    <StatusLabel status={h.status} />
                    <span className="history-text">{h.instruction}</span>
                    <span className="meta mono">{dateTime(h.created_at)}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </nav>

        <main className="main">
          <form
            className="composer"
            onSubmit={(e) => {
              e.preventDefault();
              if (instruction.trim()) void start();
            }}
          >
            <label htmlFor="instruction">Instruction</label>
            <textarea
              id="instruction"
              rows={3}
              maxLength={2000}
              value={instruction}
              placeholder="e.g. List all orders for customer 1234."
              onChange={(e) => setInstruction(e.target.value)}
            />
            <div className="actions">
              <button
                type="submit"
                className={slipVisible ? "btn-secondary" : "btn-primary"}
                disabled={!hasKey || !instruction.trim() || busy !== null}
              >
                {busy === "create" ? "Starting run…" : "Run instruction"}
              </button>
              <button type="button" className="btn-text" onClick={() => setInstruction(EXAMPLE)}>
                Use the delayed-orders example
              </button>
            </div>
          </form>

          <p
            role="status"
            className={notice ? `notice notice-${notice.kind}` : "visually-hidden"}
          >
            {notice?.text ?? ""}
          </p>

          {run && selected ? (
            <RunSheet run={run} steps={steps} onDecide={decide} onCancel={cancel} busy={busy} />
          ) : (
            <p className="meta empty">
              Select a run to see its plan, log and tool calls, or start a new one.
            </p>
          )}
        </main>
      </div>
    </>
  );
}

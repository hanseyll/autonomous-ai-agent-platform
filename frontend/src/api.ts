// Thin typed client for /api/v1. Everything shown in the UI comes from these calls.

export type ExecutionStatus =
  | "PENDING"
  | "RUNNING"
  | "AWAITING_APPROVAL"
  | "COMPLETED"
  | "FAILED"
  | "CANCELLED";

export interface ToolError {
  category: string;
  message: string;
}

export interface Action {
  call_id: string;
  tool: string;
  arguments: Record<string, unknown>;
  status: string;
  risk_level: string | null;
  approval_id: string | null;
  error: ToolError | null;
  output: Record<string, unknown> | null;
  verified: boolean | null;
}

export interface Approval {
  id: string;
  tool: string;
  arguments: Record<string, unknown>;
  risk_level: string;
  reason: string;
  status: string;
  requested_by: string;
  requested_at: string;
  expires_at: string;
  decided_by: string | null;
  decided_at: string | null;
  decision_comment: string | null;
}

export interface PlanAction {
  step: number;
  tool: string;
  purpose: string;
  depends_on: number[];
  repeat_for_each: boolean;
}

export interface FinalResponse {
  outcome: string;
  summary: string;
  model_summary: string | null;
  warnings: string[];
  data: {
    delayed_order_ids: string[];
    tickets_created: string[];
    tickets_already_open: string[];
    tickets_verified: string[];
  };
}

export interface Execution {
  id: string;
  status: ExecutionStatus;
  instruction: string;
  created_by: string;
  llm_provider: string;
  model: string;
  created_at: string;
  finished_at: string | null;
  stop_reason: string | null;
  error: ToolError | null;
  plan: { goal: string; actions: PlanAction[] } | null;
  actions: Action[];
  pending_approval: Approval | null;
  approvals: Approval[];
  final_response: FinalResponse | null;
  warnings: string[];
  metrics: {
    iterations: number;
    llm_calls: number;
    tool_calls: number;
    prompt_tokens: number;
    completion_tokens: number;
    estimated_cost_usd: number;
    duration_ms: number;
  };
}

export interface ExecutionListItem {
  id: string;
  status: ExecutionStatus;
  instruction: string;
  created_at: string;
  outcome: string | null;
}

export interface Step {
  sequence: number;
  node: string;
  status: string;
  summary: string;
  detail: Record<string, unknown>;
  started_at: string;
  duration_ms: number;
}

export interface Page<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
  ) {
    super(message);
  }
}

const KEY_STORAGE = "agent-console-api-key";
export const getKey = (): string => sessionStorage.getItem(KEY_STORAGE) ?? "";
export const setKey = (key: string): void => {
  if (key) sessionStorage.setItem(KEY_STORAGE, key);
  else sessionStorage.removeItem(KEY_STORAGE);
};

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`/api/v1${path}`, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${getKey()}`,
      ...(init.headers ?? {}),
    },
  });
  if (!res.ok) {
    let code = "http_error";
    let message = `Request failed with HTTP ${res.status}.`;
    try {
      const body = await res.json();
      code = body.error?.code ?? code;
      message = body.error?.message ?? message;
    } catch {
      /* non-JSON error body: keep the generic message */
    }
    throw new ApiError(res.status, code, message);
  }
  return (await res.json()) as T;
}

export const api = {
  list: () => call<Page<ExecutionListItem>>("/agent/executions?page_size=30"),
  get: (id: string) => call<Execution>(`/agent/executions/${id}`),
  steps: (id: string) => call<Page<Step>>(`/agent/executions/${id}/steps?page_size=200`),
  create: (instruction: string) =>
    call<Execution>("/agent/executions", {
      method: "POST",
      body: JSON.stringify({ instruction }),
    }),
  decide: (id: string, decision: "approve" | "reject", approvalId: string, comment?: string) =>
    call<Execution>(`/agent/executions/${id}/${decision}`, {
      method: "POST",
      body: JSON.stringify({ approval_id: approvalId, comment: comment || null }),
    }),
  cancel: (id: string) => call<Execution>(`/agent/executions/${id}/cancel`, { method: "POST" }),
};

export const isTerminal = (s: ExecutionStatus): boolean =>
  s === "COMPLETED" || s === "FAILED" || s === "CANCELLED";

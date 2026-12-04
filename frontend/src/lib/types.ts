export type Role = "viewer" | "developer" | "admin" | "owner";
export const ROLES: Role[] = ["viewer", "developer", "admin", "owner"];
export const FINAL = [
  "finished",
  "unverified",
  "rejected",
  "cancelled",
  "budget_exceeded",
  "refused",
  "failed",
];

export interface Paged<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
}

export interface User {
  id: string;
  email: string;
  name: string;
}

export interface Org {
  id: string;
  name: string;
  role: Role;
}

export interface Me {
  user: User;
  organisations: Org[];
}

export interface Repository {
  id: string;
  kind: string;
  full_name: string;
  default_branch: string | null;
  index_status: string;
  index_error: string | null;
  indexed_commit: string | null;
  last_indexed_at: string | null;
  embedding_model: string | null;
  file_count: number;
  chunk_count: number;
  languages: Record<string, number>;
}

export interface SearchHit {
  citation: string;
  symbol: string | null;
  kind: string;
  content: string;
  matched_by: string[];
}

export interface MemoryItem {
  id: string;
  kind: string;
  title: string;
  content: string;
  status: string;
  evidence: { task_id?: string };
  updated_at: string;
}

export interface TaskSummary {
  id: string;
  title: string;
  repository: string | null;
  status: string;
  stage: string | null;
  provider: string;
  model: string;
  issue_number: number | null;
  branch: string | null;
  pr_url: string | null;
  tests_passed: boolean | null;
  iterations: number;
  input_tokens: number;
  output_tokens: number;
  cache_tokens: number;
  cost_usd: number;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface Approval {
  id: string;
  kind: "plan" | "publish";
  status: string;
  comment: string | null;
  payload: {
    action?: { repository: string; branch: string; base: string; title: string };
    verification?: { reason: string; attention: string[] };
    security_warnings?: string[];
  };
}

export interface TaskDetail extends TaskSummary {
  trace_id: string;
  description: string;
  commit_sha: string | null;
  plan: {
    steps?: { id: number; title: string; description: string; files: string[] }[];
    acceptance_criteria?: string[];
    risks?: string[];
  };
  report: {
    verification?: { attention?: string[]; reason?: string };
    review_summary?: string | null;
    review_tools?: Record<string, string> | null;
    research?: { summary: string; citations: { citation: string; symbol: string | null }[] } | null;
  };
  summary: string | null;
  error: string | null;
  approvals: Approval[];
}

export interface TraceEvent {
  seq: number;
  type: string;
  agent: string | null;
  // Depends on the type; everything that reads it checks the values.
  payload: Record<string, unknown>;
  created_at: string;
}

export interface Finding {
  finding_id: string;
  source: string;
  rule: string;
  severity: "low" | "medium" | "high" | "critical";
  file: string;
  line: number | null;
  description: string;
  evidence: string;
  suggested_fix: string;
  verification: string;
  introduced: boolean;
  blocking: boolean;
  resolved: boolean;
  task_id?: string;
  task_title?: string;
}

export interface TestReport {
  phase: string;
  passed: number;
  failed: number;
  skipped: number;
  discovered: number;
  coverage_percent: number | null;
  duration_seconds: number;
  success: boolean;
  failures: { test: string; message: string; trace: string }[];
  created_at: string;
}

export interface ModelCall {
  agent: string;
  model: string;
  input_tokens: number;
  output_tokens: number;
  cache_tokens: number;
  cost_usd: number;
  latency_ms: number;
  retries: number;
  error: string | null;
}

export interface Stats {
  total: number;
  finished: number;
  failed: number;
  active: number;
  awaiting_approval: number;
  running_agents: number;
  success_rate: number | null;
  input_tokens: number;
  output_tokens: number;
  cache_tokens: number;
  cost_usd: number;
  agents: {
    agent: string;
    calls: number;
    tokens: number;
    cost_usd: number;
    average_latency_ms: number;
    errors: number;
  }[];
  daily: { date: string; finished: number; other: number; cost_usd: number }[];
}

export type SettingValue = string | number | boolean | null;

export interface OrgSettings {
  overrides: Record<string, SettingValue>;
  effective: Record<string, SettingValue>;
  limits: Record<string, number>;
  credentials: Record<string, "organisation" | "server" | null>;
  credential_storage: boolean;
  providers: string[];
  default_models: Record<string, string>;
  known_models: string[];
  embedding_providers: string[];
  sandbox: Record<string, SettingValue>;
  block_severity: string;
}

export interface CiRun {
  id: number;
  name: string;
  status: string;
  conclusion: string | null;
  head_branch: string;
  url: string;
  created_at: string;
}

export interface CiAnalysis {
  jobs: { job: string; step: string; category: string; errors: string[]; excerpt: string }[];
  fix_refusal: string | null;
}

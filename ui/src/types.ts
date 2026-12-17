export interface ModelSpec {
  model: string;
  effort: string;
}

export interface ModelDefaultsMap {
  claude_review: ModelSpec;
  claude_code: ModelSpec;
  agy_review: ModelSpec;
  agy_code: ModelSpec;
}

export interface WorkerHealth {
  exists: boolean;
  argv0: string[];
}

export interface SkillStatus {
  path?: string;
  installed?: boolean;
  in_sync?: boolean;
}

export interface ServerInfo {
  version: string;
  build_stamp: string;
  role: string;
  server_pid: number;
  max_concurrent_jobs: number;
  tier_boost: number;
  model_defaults?: {
    normal: ModelDefaultsMap;
    effective: ModelDefaultsMap;
  };
  workers?: {
    claude?: WorkerHealth;
    agy?: WorkerHealth;
    deepseek?: WorkerHealth;
  };
  skills?: Record<string, SkillStatus>;
  state_dir?: string;
}

export interface RateLimitInfo {
  five_hour?: number | null;
  seven_day?: number | null;
  five_hour_pct?: number | null;
  seven_day_pct?: number | null;
}

export interface LiveSummary {
  event_count: number;
  stdout_bytes: number;
  last_kind: string;
  last_title: string;
  last_ts: string;
  turns: number;
  rate_limit?: RateLimitInfo | null;
}

export interface RunningJob {
  job_id: string;
  tool: string;
  mode: string;
  task_label: string;
  model?: string;
  effort?: string;
  pid?: number | null;
  alive: boolean;
  cwd: string;
  started_at?: number;
  elapsed_s: number;
  session_id?: string | null;
  allowed_paths?: string[];
  server_pid?: number;
  other_instance?: boolean;
  log_dir?: string;
  live_summary?: LiveSummary;
}

export interface RecentJob {
  job_id: string;
  tool: string;
  mode: string;
  task_label?: string;
  model?: string;
  effort?: string;
  status: string;
  ok?: boolean;
  cwd?: string;
  started_at?: number;
  finished_at?: number;
  duration_s?: number | null;
  exit_code?: number | null;
  cost_usd?: number | null;
  num_turns?: number | null;
  changed_count?: number;
  out_of_scope_count?: number;
  denials_count?: number;
  summary_preview?: string;
  log_dir?: string;
}

export interface McpEvent {
  ts: number | string;
  t?: number;
  kind: string;
  server_pid?: number;
  role?: string;
  job_id?: string;
  tool?: string;
  mode?: string;
  model?: string;
  effort?: string;
  task_label?: string;
  cwd?: string;
  status?: string;
  reason?: string;
  detail?: unknown;
}

export interface QuotaWindow {
  utilization?: number | null;
  resets_at?: string | null;
  resets_at_epoch?: number | null;
  resets_in_s?: number | null;
  status?: string | null;
}

export interface ClaudeQuota {
  five_hour?: QuotaWindow | null;
  seven_day?: QuotaWindow | null;
  sampled_at?: string | null;
  sampled_at_epoch?: number | null;
  sampled_age_s?: number | null;
  five_hour_resets_in_min?: number | null;
  high_water?: boolean;
  job_id?: string;
}

export interface UsageSummary {
  '5h'?: Record<string, unknown>;
  '7d'?: Record<string, unknown>;
  claude_quota?: ClaudeQuota | null;
  note?: string;
}

export interface SnapshotPayload {
  ts: number | string;
  focus_job_id?: string;
  server: ServerInfo;
  running: RunningJob[];
  recent: RecentJob[];
  events: McpEvent[];
  usage?: UsageSummary;
}

export interface StreamEvent {
  index: number;
  ts: string;
  kind: string;
  title: string;
  body: string;
  meta?: Record<string, unknown>;
}

export interface PermissionDenial {
  tool_name: string;
  input_preview: string;
}

export interface JobDetailInfo {
  job_id: string;
  tool: string;
  mode: string;
  task_label?: string;
  model?: string;
  effort?: string;
  status: string;
  ok?: boolean;
  pid?: number | null;
  alive?: boolean;
  cwd?: string;
  repo_root?: string;
  session_id?: string | null;
  allowed_paths?: string[];
  started_at?: number;
  finished_at?: number;
  elapsed_s?: number;
  duration_s?: number | null;
  exit_code?: number | null;
  cost_usd?: number | null;
  num_turns?: number | null;
  summary?: string;
  log_dir?: string;
  changed_files?: string[];
  out_of_scope_files?: string[];
  modified_files?: string[];
  concurrent_job_changes?: string[];
  head_moved?: boolean;
  permission_denials?: PermissionDenial[];
  errors?: string[];
  quota_signal?: string;
  rate_limit_signal?: string;
  other_instance?: boolean;
}

export interface JobDetailPayload {
  ok: boolean;
  status?: string;
  reason?: string;
  job?: JobDetailInfo;
  prompt?: string;
  stream_events?: StreamEvent[];
  total_stream_events?: number;
  stdout_bytes?: number;
  stderr_tail?: string;
  raw_tail?: string;
}

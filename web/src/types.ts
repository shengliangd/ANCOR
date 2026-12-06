export type UiMode = 'simple' | 'advanced';
export type ThemeMode = 'dark' | 'light';
export type NavTab = 'inbox' | 'requests' | 'ai' | 'runtime';
export type FieldKey = 'outcome' | 'constraint' | 'advice' | 'context';
export type PriorityLevel = 'high' | 'medium' | 'low';

export const PRIORITY_ORDER: PriorityLevel[] = ['high', 'medium', 'low'];

export const PRIORITY_META: Record<
  PriorityLevel,
  { label: string; short: string; cls: string; rank: number }
> = {
  high: { label: '高优', short: '高', cls: 'badge-prio-high', rank: 0 },
  medium: { label: '中优', short: '中', cls: 'badge-prio-medium', rank: 1 },
  low: { label: '低优', short: '低', cls: 'badge-prio-low', rank: 2 },
};

export function normalizePriority(value?: string | null): PriorityLevel {
  if (value === 'high' || value === 'medium' || value === 'low') return value;
  return 'medium';
}

export interface HarnessOption {
  id: string;
  label: string;
  backend: string;
  adapter: string;
  args: string[];
  is_default: boolean;
  available: boolean;
  detail: string;
  capabilities: {
    supports_mcp: boolean;
    supports_resume: boolean;
    supports_readonly_fence: boolean;
    supports_model_telemetry: boolean;
  };
}

export interface PointVersion {
  version_id: string;
  point_id: string;
  field: FieldKey;
  body: string;
  revision: number;
  created_at: number;
}

export interface GrantItem {
  id: string;
  action: string;
  target: string;
  scope: string;
}

export interface QuestionReply {
  id: string;
  question_id: string;
  body: string;
  created_at: number;
}

export interface QuestionItem {
  id: string;
  request_id: string;
  request_title?: string;
  request_priority?: PriorityLevel;
  body: string;
  reason: string;
  state: 'open' | 'resolved' | 'withdrawn';
  revision: number;
  created_at: number;
  replies: QuestionReply[];
}

export interface GoalShift {
  id: number;
  shift_seq: number;
  backend?: string;
  reused_session: boolean;
  rotation_reason?: string;
  started_at: number;
  finished_at?: number;
  exit_code?: number;
  outcome?: string;
  observed_models: Array<{ model?: string; provider?: string }>;
}

export interface GoalItem {
  goal_id: string;
  parent_goal_id: string;
  request_id: string;
  status: string;
  objective: string;
  done_criteria: string;
  category?: string;
  backend?: string;
  resource_usage?: Record<string, number>;
  observed_models?: Array<{ model?: string; provider?: string }>;
  budget: {
    limits?: Record<string, number>;
    allowed?: Record<string, string[]>;
    constraints?: string[];
  };
  wait?: {
    wake_at?: number | null;
    watch_path?: string | null;
    reason?: string;
  } | null;
  handoff?: {
    verified_progress?: string | string[];
    dead_ends?: string[];
    next_step?: string;
    artifact_refs?: string[];
  } | null;
  checklist?: Array<{
    id: string;
    item: string;
    status: 'pending' | 'in_progress' | 'done' | 'skipped';
  }>;
  shifts?: GoalShift[];
}

export interface JudgeVerdict {
  id: number;
  request_id: string;
  generation: number;
  decision: 'accept' | 'reject' | 'escalate';
  summary: string;
  feedback: string[];
  artifacts: Array<{ path: string; desc: string }>;
  evidence?: {
    generation?: number;
    coverage?: Array<{ version_id: string; satisfied: boolean; evidence: string }>;
    verification?: string[];
    artifacts?: string[];
  } | null;
  runtime?: Array<{ model?: string; provider?: string }>;
  shared_models?: string[];
  created_at: number;
}

export interface ChangeRecord {
  id: string;
  request_id: string;
  actor: string;
  operations: Array<Record<string, any>>;
  created_at: number;
  committed_at?: number;
  result?: { generation?: number; status?: string };
}

export interface ProposalItem {
  id: string;
  request_id: string | null;
  request_title: string;
  request_priority?: PriorityLevel;
  kind: string;
  actor: string;
  base: Record<string, number>;
  operations: Array<Record<string, any>>;
  enriched_operations: Array<Record<string, any>>;
  created_at?: number;
  committed_at?: number | null;
  status: 'pending' | 'committed' | 'discarded';
}

export interface RequestSummary {
  id: string;
  title: string;
  priority?: PriorityLevel;
  status: string;
  target_status?: string | null;
  generation: number;
  observed_generation: number;
  open_questions_count: number;
  goals_count: number;
  running_goals_count: number;
  resource_usage?: Record<string, number>;
  progress_summary: string;
}

export interface RequestDetailPayload {
  artifacts: ArtifactItem[];
  resource_usage?: Record<string, number>;
  request: {
    id: string;
    title: string;
    priority?: PriorityLevel;
    status: string;
    target_status?: string | null;
    generation: number;
    observed_generation: number;
    title_version: number;
    control_version: number;
    content_mode: string;
    brief?: string;
  };
  content_mode: string;
  fields: Record<FieldKey, PointVersion[]>;
  field_labels: Record<FieldKey, string>;
  grants: GrantItem[];
  goals: GoalItem[];
  judge_verdicts: JudgeVerdict[];
  questions: QuestionItem[];
  notes: Array<{ id: string; body: string; updated_at: number }>;
  changes: ChangeRecord[];
  pending_proposals: ProposalItem[];
  progress_summary: string;
}

export interface InboxPayload {
  proposals: ProposalItem[];
  questions: QuestionItem[];
  acceptances: Array<{
    request: RequestDetailPayload['request'];
    latest_verdict: JudgeVerdict | null;
    artifacts: ArtifactItem[];
  }>;
  notifications: Array<{
    id: string;
    kind: string;
    message: string;
    request_id?: string;
    request_priority?: PriorityLevel;
    state: string;
    queued_at?: number;
  }>;
  total: number;
  dimmed?: Record<string, number>;
}

export interface ArtifactItem {
  path: string;
  desc: string;
  available: boolean;
  previewable: boolean;
}

export type ChatMode = 'ancor' | 'workspace';

export interface BackendModelOption {
  id: string;
  label: string;
  efforts: string[];
  default_effort?: string | null;
}

export interface BackendModelsPayload {
  preset_id: string;
  backend: string;
  adapter: string;
  default_model?: string | null;
  default_effort?: string | null;
  models: BackendModelOption[];
}

export interface ChatThread {
  id: string;
  scope_key: string;
  kind: string;
  title: string;
  subtitle: string;
  request_id?: string | null;
  question_id?: string | null;
  harness_preset_id?: string | null;
  mode?: ChatMode;
  cwd?: string | null;
  model?: string | null;
  reasoning_effort?: string | null;
  message_count?: number;
  preview?: string;
  created_at: number;
  updated_at: number;
}

export interface ChatToolTrace {
  id?: string;
  name: string;
  status: string;
  args_summary?: string;
  result_summary?: string;
  duration_ms?: number;
}

export interface ChatAttachment {
  id: string;
  name: string;
  mime: string;
  size: number;
  path: string;
  url: string;
}

export interface ChatMessage {
  client_message_id?: string | null;
  id: number;
  thread_id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  harness_id?: string | null;
  backend?: string | null;
  model?: string | null;
  tools?: ChatToolTrace[];
  proposal_ids?: string[];
  native_item_id?: string | null;
  thinking?: string | null;
  attachments?: ChatAttachment[];
  usage?: Record<string, any> | null;
  error_text?: string | null;
  created_at: number;
}

export interface HandledInboxItem {
  id: string;
  tag: string;
  title: string;
  detail?: string;
  requestId?: string | null;
  questionId?: string | null;
  ts: number;
}

export interface StagingOp {
  id: string;
  op: 'append' | 'replace' | 'invalidate';
  field: FieldKey;
  version_id?: string;
  old_body?: string;
  new_body?: string;
}

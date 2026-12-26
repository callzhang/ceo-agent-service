import type { AutomaticRepairStatus } from "../components/repair/AutomaticRepairCard";
import { request, type ConsoleResource, type ManualWechatReplyStatus } from "./console";

export interface AttemptMetadata {
  label: string;
  value: string;
}

export interface AttemptToolUse {
  title: string;
  tool: string;
  call_id: string;
  relevance: string;
  source: string;
  args: unknown;
  format: string;
  output: string;
}

export interface AttemptAgentSession {
  role: string;
  label: string;
  session_id: string;
  url: string;
}

export interface AttemptUnsubscribeReceipt {
  error_code?: string;
  operation?: string;
  reused_receipt?: boolean;
  outcome: string;
  evidence: string;
  result_text: string;
  receipt_id: string;
  entry_reference: string;
  started_at: string;
  completed_at: string;
  steps: Array<{ sequence: number; operation: string; state: string }>;
}

export interface AttemptEmail {
  classification_id: string;
  classification_url: string;
  account_id: string;
  action_type: string;
  category: string;
  action_plan_id: string;
  stable_message_identity: string;
  subject: string;
  sender: string;
  folder: string;
  received_at: string;
  rfc_message_id: string;
  candidate_source: string;
  unsubscribe: AttemptUnsubscribeReceipt | null;
}

export interface AttemptRuntimeEntry {
  role: string;
  run_id: number;
  execution_generation: string;
  attempt_number: number;
  created_at: string;
  finished_at: string;
  session_url: string;
  proposal_revision: number;
  turn_attempt: number;
  route: string;
  runtime: string;
  credential_mode: string;
  model: string;
  session_available: boolean;
  native_reason: string;
  status: string;
  run_status: string;
  failure_code: string;
  failover_permitted: boolean;
  transcript_start: number;
  transcript_end: number;
  effect_started_at: string;
}

export interface AttemptFeedbackEvent {
  rating: string;
  rating_label: string;
  rating_stars: string;
  comment: string;
  source: string;
  received_at: string;
}

export interface AttemptConsumerResult {
  confidence: string;
  information_completeness: string;
  rule_coverage: string;
  risk: string;
  error_reason: string;
  current_run: { id: number | null; status: "pending" | "running" } | null;
}

export interface AttemptHumanDecision {
  reason: string;
  requested_input?: string;
  candidate_id: number;
  candidate_digest: string;
  review_id: number;
  selection?: { option_key: string; status: string } | null;
  basis: {
    verified_facts: Array<{ assertion: string; references: string[] }>;
    rule_evidence: Array<{ assertion: string; references: string[] }>;
    quality_explanation: string;
    no_external_action_evidence: Array<{ assertion: string; references: string[] }>;
    conclusion: string;
  };
  authorization_plan: {
    summary: string;
    side_effects: string[];
    will_not_do: string[];
    readback: string[];
  } | null;
}

export interface AttemptSystemExecution {
  candidate_id: number;
  review_id: number;
  stage_index: number;
  is_current: boolean;
  execution_id: number | null;
  status: string;
  summary: string;
  error: Record<string, unknown>;
  verified_wechat_delivery?: { message_id: string; sent_at: string };
  verified_actions: number;
  total_actions: number;
  actions: Array<{
    action_index: number;
    action_identity: string;
    description: string;
    operation: string;
    status: string;
    result: Record<string, unknown>;
    receipt: { external_action_key: string; provider_result: Record<string, unknown> } | null;
  }>;
}

export interface ApprovalReview {
  summary: string[];
  scores: Pick<AttemptConsumerResult, "information_completeness" | "risk" | "rule_coverage" | "confidence">;
  decision: {
    operation: string; label: string; status: string; reason: string; remark: string;
    receipt: { external_action_key: string; provider_result: unknown } | null;
  } | null;
  status_message: string;
  judgment_reason?: string;
}

export interface OperatorReminder {
  open: boolean;
  checkable: boolean;
  accepts_minutes?: boolean;
  can_undo: boolean;
  events: Array<{ action: "close" | "reopen"; method: "manual" | "source"; at: string; token?: string; source?: string; url?: string; message: string }>;
}

export interface AttemptDetail {
  repair?: AutomaticRepairStatus | null;
  operator_reminder?: OperatorReminder | null;
  id: number;
  title: string;
  type: string;
  channel?: string;
  conversation: { label: string; title: string; trigger_sender: string };
  status: {
    raw: string;
    subject: string;
    message: string;
    requires_decision: boolean;
    attention: { kind: string; reason: string; external_effect: string; retry_at: string };
  };
  metadata: AttemptMetadata[];
  consumer_result: AttemptConsumerResult;
  approval_review?: ApprovalReview | null;
  trigger: { title: string; text: string; source_url?: string };
  audit_explanation: { title: string; text: string };
  generated_reply: { title: string; text: string };
  manual_wechat_reply?: {
    id: number;
    status: ManualWechatReplyStatus;
    reply_text: string;
    message_id: string;
    sent_at: string;
  } | null;
  delivery: {
    action_id: number;
    conversation_id: string;
    trigger_message_id: string;
    body: string;
    receipt_id: number;
    operation: string | null;
    target: string | null;
    sent_at: string;
    source_available: boolean;
    source_label: string;
    provider_message_id: string;
    provider_receipt: {
      id: number | null;
      available: boolean;
      body: string;
      result_digest: string | null;
    };
    recall_status: string;
    recalled_at: string | null;
  } | null;
  references: Array<{ title: string; source: string; relevance: string }>;
  feedback: { reviewer_feedback: string; corrected_reply: string; feedback_url: string; events: AttemptFeedbackEvent[] };
  decision_options: Array<{
    key: string; label: string; instruction: string; consequence: string; url: string;
    plan: { objective: string; actions: Array<{ description: string; operation: string; target: Record<string, unknown>; payload: Record<string, unknown> }> } | null;
    terminal_outcome: "skipped" | null; reason: string | null;
  }>;
  handoff_options?: Array<{
    key: string; label: string; instruction: string; consequence: string; url: string;
  }>;
  human_decision?: AttemptHumanDecision | null;
  system_execution?: AttemptSystemExecution | null;
  audit_summary: string;
  draft_reply: string;
  failure_reason: string;
  recovery_state: string;
  action_pills: Array<{ label: string; status: string }>;
  quality_warnings: string[];
  context_only_info: string;
  tool_uses: AttemptToolUse[];
  agent_execution_record: boolean;
  revision_count: number;
  historical_attempt?: { run_id: number | null; status: string; error: string; resolution: unknown; session_url: string } | null;
  oa: {
    process_instance_id: string; task_id: string; url: string; action: string; remark: string; result: unknown;
    decision?: ApprovalReview["decision"];
  };
  calendar: { event_id: string; response_status: string; result: unknown };
  actions: {
    can_rerun: boolean;
    rerun_block_reason: string;
    can_recall: boolean;
    can_submit_feedback: boolean;
    rerun_url: string;
    rerun_label: string;
    rerun_confirmation: string;
    recall_url: string;
    feedback_url: string;
    consumer_url: string;
    audit_url: string;
    agent_url: string;
    dingtalk_url: string;
    terminal: boolean;
    action_label: string;
  };
  email: AttemptEmail | null;
  agent_sessions: AttemptAgentSession[];
  runtime_attempts: AttemptRuntimeEntry[];
  created_at: string;
  updated_at: string;
}

export function getAttemptDetail(attemptId: string, signal?: AbortSignal) {
  return request<ConsoleResource<AttemptDetail>>(`/api/console/history/${encodeURIComponent(attemptId)}`, { signal });
}

export function getAttemptTrigger(attemptId: string, signal?: AbortSignal) {
  return request<ConsoleResource<AttemptDetail["trigger"]>>(`/api/console/history/${encodeURIComponent(attemptId)}/trigger`, { signal });
}

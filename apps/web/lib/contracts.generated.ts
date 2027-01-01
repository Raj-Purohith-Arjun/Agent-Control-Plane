// Auto-generated from packages/contracts/schemas/*.json — do not edit.

export type JsonValue = unknown;
export type RunId = string;
export type Seq = number;
export type TenantId = string;
export type Ts = string;
export type Type =
  | "run.queued"
  | "run.started"
  | "step.started"
  | "llm.request"
  | "llm.response"
  | "tool.call"
  | "tool.result"
  | "tool.error"
  | "checkpoint.saved"
  | "run.halted"
  | "run.completed"
  | "run.failed"
  | "run.cancelled";

export interface Event {
  payload?: Payload;
  run_id: RunId;
  seq: Seq;
  tenant_id: TenantId;
  ts?: Ts;
  type: Type;
}
export interface Payload {
  [k: string]: JsonValue;
}

export type HaltReason = "max_steps" | "max_wall_clock" | "max_tokens" | "loop_detected" | "cancelled" | "error";

export type Redis = string;
export type Status = string;

export interface HealthzResponse {
  redis: Redis;
  status: Status;
}

export type LoopRepeatThreshold = number;
export type LoopWindow = number;
export type MaxSteps = number;
export type MaxTokens = number;
export type MaxWallClockS = number;

export interface RunConfig {
  loop_repeat_threshold?: LoopRepeatThreshold;
  loop_window?: LoopWindow;
  max_steps?: MaxSteps;
  max_tokens?: MaxTokens;
  max_wall_clock_s?: MaxWallClockS;
}

export type CreatedAt = string;
export type OrgId = string;
export type Prompt = string | null;
export type RunStatus = "queued" | "running" | "succeeded" | "failed" | "halted" | "cancelled";
export type Step = number;
export type TokensUsed = number;
export type UpdatedAt = string;
export type Version = number;

export interface RunState {
  config?: RunConfig;
  created_at?: CreatedAt;
  halt_reason?: HaltReason | null;
  org_id: OrgId;
  prompt?: Prompt;
  run_id: RunId;
  status?: RunStatus;
  step?: Step;
  tenant_id: TenantId;
  tokens_used?: TokensUsed;
  updated_at?: UpdatedAt;
  version?: Version;
}



export type Id = string;
export type Name = string;

export interface ToolCall {
  arguments?: Arguments;
  id: Id;
  name: Name;
}
export interface Arguments {
  [k: string]: JsonValue;
}

export type CallId = string;
export type Error = string | null;
export type Ok = boolean;
export type Output = {
  [k: string]: JsonValue;
} | null;

export interface ToolResult {
  call_id: CallId;
  error?: Error;
  ok: Ok;
  output?: Output;
}

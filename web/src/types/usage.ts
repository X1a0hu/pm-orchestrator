import type { HarnessBackend, ReasoningEffort } from "./api";

export type UsageGrouping = "actor" | "model" | "phase" | "attempt";

export interface UsageTotals {
  calls: number;
  reported_calls: number;
  input_calls: number;
  output_calls: number;
  cache_calls: number;
  session_calls: number;
  reused_calls: number | null;
  failed_calls: number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
  reasoning_tokens: number | null;
  cached_input_tokens: number | null;
  cache_sample_input: number | null;
  cache_sample_hits: number | null;
  duration_ms: number | null;
  prompt_chars: number | null;
}

export interface UsageRow extends UsageTotals {
  actor?: string;
  backend?: HarnessBackend;
  model?: string;
  model_source?: "runtime" | "requested" | "unknown";
  effort?: ReasoningEffort | null;
  phase?: string;
  spec_version?: number | null;
  order_id?: string;
  attempt_id?: string;
}

export interface UsagePage {
  totals: UsageTotals;
  group_by: UsageGrouping;
  groups: UsageRow[];
  has_more: boolean;
}

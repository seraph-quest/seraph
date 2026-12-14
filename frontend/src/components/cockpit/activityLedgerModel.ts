// Activity ledger grouping, labels and normalisation (#1516).
// Moved verbatim from CockpitView.tsx; behaviour is unchanged.
import { activitySpendBucketLabel, formatUsd, readActionList } from "./cockpitViewShared";
import type { ActivityLedgerCategory, ActivityLedgerEntry, ActivityLedgerFilter, ActivityLedgerGroup, ActivityLedgerGroupChild, ActivityLedgerSummary } from "./cockpitViewTypes";
import type { OperatorEntity } from "./cockpitViewTypes";
export function activityStatusLabel(value: ActivityLedgerEntry): string {
  return `${value.kind.replace(/_/g, " ")} · ${value.status.replace(/_/g, " ")}`;
}

export function activityCategoryLabel(value: ActivityLedgerFilter): string {
  return value === "all" ? "All" : value.replace(/_/g, " ");
}

export function _modelLabelForRow(model: string): string {
  return model.replace(/^openrouter\//, "").replace(/^anthropic\//, "").replace(/[_/-]+/g, " ");
}

export function formatDuration(valueMs: number | null | undefined): string | null {
  if (typeof valueMs !== "number" || Number.isNaN(valueMs) || valueMs <= 0) return null;
  if (valueMs >= 60_000) return `${(valueMs / 60_000).toFixed(1)}m`;
  if (valueMs >= 1000) return `${(valueMs / 1000).toFixed(1)}s`;
  return `${Math.round(valueMs)}ms`;
}

export function activityEmoji(value: ActivityLedgerEntry): string {
  if (value.kind === "llm_call") return "🤖";
  if (value.kind === "workflow_run") return "⚙️";
  if (value.kind === "approval") return "⏳";
  if (value.kind === "extension") return "🧩";
  if (value.kind === "notification" || value.kind === "queued_insight" || value.kind === "intervention") return "📣";
  if (value.kind === "routing") return "🧭";
  if (value.kind === "tool_call" || value.kind === "tool_result" || value.kind === "tool_failed") return "🔧";
  if (value.kind === "agent_run") return "✨";
  if (value.kind === "scheduler_job") return "🗓️";
  if (value.kind === "background_task") {
    const title = value.title.toLowerCase();
    if (title.includes("memory")) return "🧠";
    if (title.includes("skill")) return "📚";
    return "💤";
  }
  if (value.kind === "delivery") return "📨";
  if (value.kind === "integration") return "🔌";
  if (value.status === "failed" || value.status === "timed_out") return "⛔";
  return "•";
}

export function activityGroupKey(value: ActivityLedgerEntry): string {
  if (value.group_key) return value.group_key;
  const requestId = typeof value.metadata?.request_id === "string" ? value.metadata.request_id : null;
  if (requestId) return `request:${requestId}`;
  if (value.kind === "workflow_run") return `workflow:${value.id}`;
  if (value.kind === "approval") return `approval:${value.id}`;
  if (value.kind === "notification" || value.kind === "queued_insight" || value.kind === "intervention") {
    return `guardian:${value.id}`;
  }
  return `${value.kind}:${value.thread_id ?? "ambient"}:${value.updated_at}`;
}

export function activityLeadPriority(value: ActivityLedgerEntry): number {
  switch (value.kind) {
    case "approval":
      return 0;
    case "workflow_run":
      return 1;
    case "extension":
      return 2;
    case "intervention":
    case "notification":
    case "queued_insight":
      return 3;
    case "agent_run":
      return 4;
    case "llm_call":
      return 5;
    case "routing":
      return 6;
    case "tool_call":
    case "tool_result":
    case "tool_failed":
      return 7;
    default:
      return 8;
  }
}

export function chooseActivityLead(items: ActivityLedgerEntry[]): ActivityLedgerEntry {
  return [...items].sort((left, right) => {
    const priorityDelta = activityLeadPriority(left) - activityLeadPriority(right);
    if (priorityDelta !== 0) return priorityDelta;
    return new Date(right.updated_at).getTime() - new Date(left.updated_at).getTime();
  })[0];
}

export function activityRowMeta(value: ActivityLedgerEntry): string {
  if (value.kind === "extension") {
    const parts: string[] = [activityStatusLabel(value)];
    if (typeof value.metadata?.action === "string" && value.metadata.action.trim()) {
      parts.push(value.metadata.action.replace(/_/g, " "));
    }
    if (typeof value.metadata?.location === "string" && value.metadata.location.trim()) {
      parts.push(value.metadata.location);
    }
    if (typeof value.metadata?.kind === "string" && value.metadata.kind.trim()) {
      parts.push(value.metadata.kind);
    }
    if (typeof value.metadata?.version === "string" && value.metadata.version.trim()) {
      parts.push(value.metadata.version);
    }
    return parts.join(" · ");
  }
  const parts: string[] = [activityStatusLabel(value)];
  if (value.thread_label) parts.push(value.thread_label);
  if (typeof value.metadata?.capability_family === "string" && value.metadata.capability_family.trim()) {
    parts.push(activitySpendBucketLabel(String(value.metadata.capability_family)));
  }
  if (typeof value.metadata?.runtime_path === "string" && value.metadata.runtime_path.trim()) {
    parts.push(String(value.metadata.runtime_path));
  }
  if (value.model) parts.push(_modelLabelForRow(value.model));
  if (value.provider) parts.push(value.provider);
  const duration = formatDuration(value.duration_ms);
  if (duration) parts.push(duration);
  const usd = formatUsd(value.cost_usd);
  if (usd) parts.push(usd);
  if (typeof value.prompt_tokens === "number" && typeof value.completion_tokens === "number") {
    const total = value.prompt_tokens + value.completion_tokens;
    if (total > 0) parts.push(`${total} tok`);
  }
  return parts.join(" · ");
}

export function activityRoutingSummary(value: ActivityLedgerEntry): string {
  if (value.kind !== "routing") return value.summary;
  return [
    `model ${String(value.metadata?.selected_model ?? value.model ?? "unknown")}`,
    typeof value.metadata?.selected_source === "string" ? String(value.metadata.selected_source) : null,
    typeof value.metadata?.reroute_cause === "string" ? String(value.metadata.reroute_cause) : null,
    value.metadata?.max_budget_class ? `budget ${String(value.metadata.max_budget_class)}` : null,
    value.metadata?.required_task_class ? `task ${String(value.metadata.required_task_class)}` : null,
  ].filter(Boolean).join(" · ");
}

export function activityLeadDetail(value: ActivityLedgerEntry): string | null {
  if (value.kind === "routing") return activityRoutingSummary(value);
  if (value.kind === "llm_call") {
    return [
      typeof value.metadata?.runtime_path === "string" ? `runtime ${String(value.metadata.runtime_path)}` : null,
      typeof value.metadata?.selected_source === "string" ? `target ${String(value.metadata.selected_source)}` : null,
      typeof value.metadata?.max_budget_class === "string" ? `budget ${String(value.metadata.max_budget_class)}` : null,
      typeof value.metadata?.required_task_class === "string" ? `task ${String(value.metadata.required_task_class)}` : null,
    ].filter(Boolean).join(" · ") || null;
  }
  if (value.kind === "extension" && typeof value.metadata?.error === "string" && value.metadata.error.trim()) {
    return value.metadata.error;
  }
  return null;
}

export function activityChildMeta(value: ActivityLedgerEntry): string {
  if (value.kind === "llm_call") {
    const baseMeta = activityRowMeta(value);
    const llmMeta = [
      Array.isArray(value.metadata?.required_policy_intents) && value.metadata.required_policy_intents.length
        ? `intents ${value.metadata.required_policy_intents.join(", ")}`
        : null,
      typeof value.metadata?.max_cost_tier === "string" ? `cost ${String(value.metadata.max_cost_tier)}` : null,
      typeof value.metadata?.max_latency_tier === "string" ? `latency ${String(value.metadata.max_latency_tier)}` : null,
    ].filter(Boolean).join(" · ");
    return [baseMeta, llmMeta].filter(Boolean).join(" · ");
  }
  if (value.kind !== "routing") return activityRowMeta(value);
  return [
    Array.isArray(value.metadata?.required_policy_intents) && value.metadata.required_policy_intents.length
      ? `intents ${value.metadata.required_policy_intents.join(", ")}`
      : null,
    value.metadata?.max_cost_tier ? `cost ${String(value.metadata.max_cost_tier)}` : null,
    value.metadata?.max_latency_tier ? `latency ${String(value.metadata.max_latency_tier)}` : null,
    typeof value.metadata?.rejected_target_count === "number"
      && value.metadata.rejected_target_count > 0
      ? `rejected ${String(value.metadata.rejected_target_count)}`
      : null,
  ].filter(Boolean).join(" · ");
}

export function activityLeadMeta(value: ActivityLedgerEntry): string {
  if (value.kind === "routing") return activityChildMeta(value);
  return activityRowMeta(value);
}

export function activityInspectorEntity(value: ActivityLedgerEntry): OperatorEntity {
  return {
    entityType: "activity_item",
    name: value.title,
    meta: activityStatusLabel(value),
    summary: value.summary,
    details: {
      category: value.category,
      source: value.source,
      thread: value.thread_label ?? value.thread_id ?? "ambient",
      status: value.status,
      continue_message: value.continue_message ?? "",
      replay_allowed: value.replay_allowed ?? false,
      replay_block_reason: value.replay_block_reason ?? "none",
      model: value.model ?? "n/a",
      provider: value.provider ?? "n/a",
      prompt_tokens: value.prompt_tokens ?? 0,
      completion_tokens: value.completion_tokens ?? 0,
      cost_usd: value.cost_usd ?? 0,
      duration_ms: value.duration_ms ?? 0,
      metadata: value.metadata ?? {},
      recommended_actions: value.recommended_actions ?? [],
    },
  };
}

export function workflowStepChildren(value: ActivityLedgerEntry): ActivityLedgerGroupChild[] {
  const stepRecords = Array.isArray(value.metadata?.step_records)
    ? value.metadata.step_records as Array<Record<string, unknown>>
    : [];
  return stepRecords.flatMap((record, index) => {
    const tool = typeof record.tool === "string" ? record.tool : "step";
    const status = typeof record.status === "string" ? record.status : "recorded";
    const duration = typeof record.duration_ms === "number" ? formatDuration(record.duration_ms) : null;
    const summary = typeof record.summary === "string"
      ? record.summary
      : typeof record.result_summary === "string"
        ? record.result_summary
        : typeof record.error_summary === "string"
          ? record.error_summary
          : "No step summary recorded.";
    return [{
      key: `${value.id}:step:${typeof record.id === "string" ? record.id : index}`,
      icon: "🔧",
      label: tool.replace(/_/g, " "),
      summary,
      meta: [status.replace(/_/g, " "), duration].filter(Boolean).join(" · "),
      status,
    }];
  });
}

export function activityGroupFooter(items: ActivityLedgerEntry[], lead: ActivityLedgerEntry): string | null {
  const toolCount = items.filter((item) => ["tool_call", "tool_result", "tool_failed"].includes(item.kind)).length;
  const llmCount = items.filter((item) => item.kind === "llm_call").length;
  const approvalCount = items.filter((item) => item.kind === "approval").length;
  const failureCount = items.filter((item) => item.status === "failed" || item.status === "timed_out").length;
  const workflowStepCount = Array.isArray(lead.metadata?.step_records) ? lead.metadata.step_records.length : 0;
  const totalDurationMs = items.reduce((sum, item) => sum + (item.duration_ms ?? 0), 0)
    + (Array.isArray(lead.metadata?.step_records)
      ? (lead.metadata.step_records as Array<Record<string, unknown>>).reduce(
        (sum, record) => sum + (typeof record.duration_ms === "number" ? record.duration_ms : 0),
        0,
      )
      : 0);

  const parts: string[] = [];
  if (workflowStepCount > 0) {
    parts.push(`${workflowStepCount} step${workflowStepCount === 1 ? "" : "s"} recorded`);
  } else if (toolCount > 0) {
    parts.push(`${toolCount} tool${toolCount === 1 ? "" : "s"}`);
  }
  if (llmCount > 0) parts.push(`${llmCount} model call${llmCount === 1 ? "" : "s"}`);
  if (approvalCount > 0) parts.push(`${approvalCount} pending`);
  if (parts.length === 0) return null;
  const duration = formatDuration(totalDurationMs);
  const prefix = failureCount > 0 ? "⛔" : "⚡";
  return `${prefix} ${parts.join(" · ")}${duration ? ` in ${duration} total` : ""}`;
}

export function buildActivityLedgerGroups(items: ActivityLedgerEntry[]): ActivityLedgerGroup[] {
  const groups = new Map<string, ActivityLedgerEntry[]>();
  items.forEach((item) => {
    const key = activityGroupKey(item);
    const existing = groups.get(key);
    if (existing) {
      existing.push(item);
    } else {
      groups.set(key, [item]);
    }
  });

  return [...groups.entries()]
    .map(([key, groupItems]) => {
      const lead = chooseActivityLead(groupItems);
      const groupChildren = groupItems
        .filter((item) => item.id !== lead.id)
        .sort((left, right) => new Date(left.created_at).getTime() - new Date(right.created_at).getTime())
        .map((item) => ({
          key: item.id,
          icon: activityEmoji(item),
          label: item.title,
          summary: activityRoutingSummary(item),
          meta: activityChildMeta(item),
          status: item.status,
          item,
        }));
      const stepChildren = lead.kind === "workflow_run" ? workflowStepChildren(lead) : [];
      const children = [...stepChildren, ...groupChildren];
      return {
        key,
        lead,
        icon: activityEmoji(lead),
        title: lead.title,
        summary: lead.summary,
        detail: activityLeadDetail(lead),
        meta: activityLeadMeta(lead),
        footer: activityGroupFooter(groupItems, lead),
        updatedAt: groupItems.reduce(
          (latest, item) => (new Date(item.updated_at).getTime() > new Date(latest).getTime() ? item.updated_at : latest),
          lead.updated_at,
        ),
        children,
      };
    })
    .sort((left, right) => new Date(right.updatedAt).getTime() - new Date(left.updatedAt).getTime());
}

export function activityEntryHasRowAction(value: ActivityLedgerEntry): boolean {
  return Boolean(
    value.continue_message
      || (value.replay_draft && value.replay_allowed !== false)
      || (value.recommended_actions && value.recommended_actions.length > 0),
  );
}

export function activityGroupActionTarget(group: ActivityLedgerGroup): ActivityLedgerEntry {
  if (activityEntryHasRowAction(group.lead)) return group.lead;
  for (const child of group.children) {
    if (child.item && activityEntryHasRowAction(child.item)) return child.item;
  }
  return group.lead;
}

export function deriveActivitySummary(items: ActivityLedgerEntry[]): ActivityLedgerSummary {
  const llmItems = items.filter((item) => item.kind === "llm_call");
  const normalizedBucketKey = (value: unknown, fallback: string) => {
    if (typeof value !== "string") return fallback;
    const normalized = value.trim();
    return normalized || fallback;
  };
  const bucketBy = (field: "runtime_path" | "capability_family", fallback: string) => {
    const buckets = new Map<string, { key: string; calls: number; cost_usd: number; input_tokens: number; output_tokens: number }>();
    llmItems.forEach((item) => {
      const key = normalizedBucketKey(item.metadata?.[field], fallback);
      const current = buckets.get(key) ?? { key, calls: 0, cost_usd: 0, input_tokens: 0, output_tokens: 0 };
      current.calls += 1;
      current.cost_usd += item.cost_usd ?? 0;
      current.input_tokens += item.prompt_tokens ?? 0;
      current.output_tokens += item.completion_tokens ?? 0;
      buckets.set(key, current);
    });
    return Array.from(buckets.values()).sort((left, right) => right.cost_usd - left.cost_usd || right.calls - left.calls);
  };
  return {
    window_hours: 24,
    started_at: new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString(),
    total_items: items.length,
    visible_items: items.length,
    is_partial: false,
    partial_sources: [],
    pending_approvals: items.filter((item) => item.kind === "approval").length,
    failure_count: items.filter((item) => ["failed", "timed_out"].includes(item.status)).length,
    llm_call_count: llmItems.length,
    llm_cost_usd: llmItems.reduce((sum, item) => sum + (item.cost_usd ?? 0), 0),
    input_tokens: llmItems.reduce((sum, item) => sum + (item.prompt_tokens ?? 0), 0),
    output_tokens: llmItems.reduce((sum, item) => sum + (item.completion_tokens ?? 0), 0),
    user_triggered_llm_calls: llmItems.filter((item) => ["rest_chat", "websocket_chat"].includes(item.source)).length,
    autonomous_llm_calls: llmItems.filter((item) => !["rest_chat", "websocket_chat"].includes(item.source)).length,
    llm_cost_by_runtime_path: bucketBy("runtime_path", "unattributed"),
    llm_cost_by_capability_family: bucketBy("capability_family", "unattributed"),
    categories: {
      llm: items.filter((item) => item.category === "llm").length,
      workflow: items.filter((item) => item.category === "workflow").length,
      approval: items.filter((item) => item.category === "approval").length,
      guardian: items.filter((item) => item.category === "guardian").length,
      agent: items.filter((item) => item.category === "agent").length,
      system: items.filter((item) => item.category === "system").length,
    },
  };
}

export function normalizeActivityLedgerEntry(raw: Record<string, unknown>): ActivityLedgerEntry {
  const kind = typeof raw.kind === "string" ? raw.kind : "system";
  const category = (typeof raw.category === "string" ? raw.category : (
    kind === "llm_call" || kind === "routing"
      ? "llm"
      : kind === "workflow_run"
        ? "workflow"
        : kind === "approval"
          ? "approval"
          : ["notification", "queued_insight", "intervention"].includes(kind)
            ? "guardian"
            : ["agent_run", "tool_call", "tool_result", "tool_failed"].includes(kind)
              ? "agent"
              : "system"
  )) as ActivityLedgerCategory;

  return {
    id: typeof raw.id === "string" ? raw.id : crypto.randomUUID(),
    kind,
    category,
    group_key: typeof raw.group_key === "string" ? raw.group_key : null,
    title: typeof raw.title === "string" ? raw.title : kind.replace(/_/g, " "),
    summary: typeof raw.summary === "string" ? raw.summary : "",
    status: typeof raw.status === "string" ? raw.status : "unknown",
    created_at: typeof raw.created_at === "string" ? raw.created_at : new Date().toISOString(),
    updated_at: typeof raw.updated_at === "string" ? raw.updated_at : (typeof raw.created_at === "string" ? raw.created_at : new Date().toISOString()),
    thread_id: typeof raw.thread_id === "string" ? raw.thread_id : null,
    thread_label: typeof raw.thread_label === "string" ? raw.thread_label : null,
    continue_message: typeof raw.continue_message === "string" ? raw.continue_message : null,
    replay_draft: typeof raw.replay_draft === "string" ? raw.replay_draft : null,
    replay_allowed: typeof raw.replay_allowed === "boolean" ? raw.replay_allowed : false,
    replay_block_reason: typeof raw.replay_block_reason === "string" ? raw.replay_block_reason : null,
    recommended_actions: readActionList(raw.recommended_actions),
    source: typeof raw.source === "string" ? raw.source : "activity",
    model: typeof raw.model === "string" ? raw.model : null,
    provider: typeof raw.provider === "string" ? raw.provider : null,
    prompt_tokens: typeof raw.prompt_tokens === "number" ? raw.prompt_tokens : null,
    completion_tokens: typeof raw.completion_tokens === "number" ? raw.completion_tokens : null,
    cost_usd: typeof raw.cost_usd === "number" ? raw.cost_usd : null,
    duration_ms: typeof raw.duration_ms === "number" ? raw.duration_ms : null,
    metadata: (raw.metadata && typeof raw.metadata === "object" && !Array.isArray(raw.metadata))
      ? raw.metadata as Record<string, unknown>
      : {},
  };
}
export const ACTIVITY_LEDGER_FILTERS: ActivityLedgerFilter[] = [
  "all",
  "llm",
  "workflow",
  "approval",
  "guardian",
  "agent",
  "system",
];

import { describe, expect, it } from "vitest";

import { modelFabricExternalContentLabel } from "../components/settings/settingsData";
import { validateCalendarExecution } from "./calendar";
import { normalizeModelFabricRuntime } from "./modelFabric";

// #1111: callers that read external content run on their own routes, and
// rows recorded before the move (naming strategist_agent) still load.

const workload = (origins: string[]) => ({
  selected: null, attempted: null, attempt_count: 0, last_outcome: "succeeded", fallback_used: false,
  fallback_reason_code: null, degradation_codes: [], succeeded: null, persistence: "persisted",
  persistence_error_code: null, receipt_persistence_degraded: false, last_workload: "interactive",
  last_content_origins: origins,
});

describe("Settings shows the external-content routes (#1111)", () => {
  const runtime = normalizeModelFabricRuntime({
    status: "ready",
    topology: { text: ["strategist_agent", "mail_reply_draft"], vlm: [] },
    runtime_paths: { mail_reply_draft: workload(["external_untrusted"]), strategist_agent: workload(["canonical_memory"]) },
    workloads: {},
    route_specs: {
      strategist_agent: { workload: "background", content_origin: "canonical_memory", task_class: "agent_reasoning", replaces: null },
      mail_reply_draft: { workload: "interactive", content_origin: "external_untrusted", task_class: "report_synthesis", replaces: "strategist_agent" },
      guardian_opportunity_assessment: { workload: "background", content_origin: "external_untrusted", task_class: "agent_reasoning", replaces: "strategist_agent" },
      broken: { workload: 1 },
    },
  });

  it("parses each route spec and the receipt's recorded origins", () => {
    expect(runtime?.route_specs?.mail_reply_draft).toEqual({
      workload: "interactive", content_origin: "external_untrusted", task_class: "report_synthesis", replaces: "strategist_agent",
    });
    expect(runtime?.route_specs?.broken).toBeUndefined();
    expect(runtime?.runtime_paths.mail_reply_draft?.last_content_origins).toEqual(["external_untrusted"]);
    expect(runtime?.runtime_paths.mail_reply_draft?.last_workload).toBe("interactive");
  });

  it("lists only external-content routes with the route they replaced", () => {
    expect(modelFabricExternalContentLabel(runtime)).toBe(
      "guardian_opportunity_assessment: background, untrusted data, was strategist_agent · "
      + "mail_reply_draft: interactive, untrusted data, was strategist_agent, last receipt external_untrusted",
    );
    expect(modelFabricExternalContentLabel(null)).toBe("no route metadata");
  });
});

describe("a meeting brief's effective route (#1111)", () => {
  const execution = (route: Record<string, unknown>) => ({
    capability_id: "calendar.meeting-prep.v1", job_id: "calendar:job-1", durable_status: "succeeded",
    connection_id: null, connection_revision: null, consent_id: null, consent_revision: null, event_binding_id: null,
    event_key: null, event_revision: null, calendar_list_revision: null, read_1: null, read_2: null,
    effective_route: route, artifact_id: null, file_path: null, content_sha256: null, readback_id: null,
    verified_at: null, memory_status: "no_learning", failure_code: null, recovery_action: null,
  });
  const route = (runtime_path: string, provider: string) => ({
    runtime_path, provider, model: "Qwen/Qwen3.8-27B", upstream_provider: "near_tee", profile_id: "near_tee.text",
    admission_digest: "sha256:" + "a".repeat(64), status: "succeeded", cost_microusd: 12,
  });

  it("shows the meeting_prep route on its slot provider", () => {
    expect(validateCalendarExecution(execution(route("meeting_prep", "near_tee")))?.effective_route).toMatchObject({
      runtime_path: "meeting_prep", provider: "near_tee", model: "Qwen/Qwen3.8-27B",
    });
  });

  it("still shows a brief recorded on strategist_agent before #1111", () => {
    expect(validateCalendarExecution(execution(route("strategist_agent", "openrouter")))?.effective_route?.runtime_path)
      .toBe("strategist_agent");
  });

  it("refuses any other route or provider", () => {
    expect(validateCalendarExecution(execution(route("chat_agent", "near_tee")))?.effective_route).toBeNull();
    expect(validateCalendarExecution(execution(route("meeting_prep", "somewhere")))?.effective_route).toBeNull();
  });
});

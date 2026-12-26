import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  ArmoryView,
  AudioOwnership,
  CodexView,
  CompanionState,
  EntityWikiTab,
  HostPlatform,
  JudgmentRuleStatus,
  SkillDiffReviewer,
  SkillDraftStatus,
  ThemeMode,
  WikiCategory,
  type SeraphHostBridge,
} from "../index";

function makeS5Bridge(opts: { paired?: boolean } = {}) {
  const paired = Boolean(opts.paired);
  const calls: Array<{ path: string; method: string; body?: string }> = [];

  let aliceRoleValue = "Staff Engineer";
  let aliceRoleRev = 1;
  let aliceRoleActive = true;
  let skillDraftStatus = SkillDraftStatus.PendingReview;
  let ruleDraftStatus = JudgmentRuleStatus.PendingReview;
  let ruleDraftRev = 1;
  let ruleAcceptedText: string | null = null;

  const apiFetch = vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = typeof init?.body === "string" ? init.body : undefined;
    calls.push({ path, method, body });

    if (path.startsWith("/api/memory/wiki/entities?")) {
      const url = new URL(`http://test${path}`);
      const cat = url.searchParams.get("category");
      const all = [
        {
          entity_id: "ent-alice",
          canonical_name: "Alice Chen",
          entity_type: "person",
          category: WikiCategory.People,
          active_fact_count: aliceRoleActive ? 1 : 0,
          edge_count: 1,
          updated_at: "2026-12-20T08:00:00Z",
        },
        {
          entity_id: "ent-apollo",
          canonical_name: "Project Apollo",
          entity_type: "project",
          category: WikiCategory.Projects,
          active_fact_count: 1,
          edge_count: 1,
          updated_at: "2026-12-20T08:00:00Z",
        },
        {
          entity_id: "ent-repo",
          canonical_name: "seraph-quest/seraph",
          entity_type: "project",
          category: WikiCategory.Repos,
          active_fact_count: 1,
          edge_count: 1,
          updated_at: "2026-12-20T08:00:00Z",
        },
        {
          entity_id: "ent-dec",
          canonical_name: "Decision: Two-Tier Runtime",
          entity_type: "obligation",
          category: WikiCategory.Decisions,
          active_fact_count: 1,
          edge_count: 0,
          updated_at: "2026-12-20T08:00:00Z",
        },
      ];
      const filtered = cat ? all.filter((item) => item.category === cat) : all;
      return new Response(
        JSON.stringify({
          entities: filtered,
          total: filtered.length,
          category_counts: { People: 1, Projects: 1, Repos: 1, Decisions: 1 },
        }),
        { status: 200 },
      );
    }

    if (path === "/api/memory/wiki/entities") {
      return new Response(
        JSON.stringify({
          entities: [
            {
              entity_id: "ent-alice",
              canonical_name: "Alice Chen",
              entity_type: "person",
              category: WikiCategory.People,
              active_fact_count: aliceRoleActive ? 1 : 0,
              edge_count: 1,
              updated_at: "2026-12-20T08:00:00Z",
            },
            {
              entity_id: "ent-apollo",
              canonical_name: "Project Apollo",
              entity_type: "project",
              category: WikiCategory.Projects,
              active_fact_count: 1,
              edge_count: 1,
              updated_at: "2026-12-20T08:00:00Z",
            },
            {
              entity_id: "ent-repo",
              canonical_name: "seraph-quest/seraph",
              entity_type: "project",
              category: WikiCategory.Repos,
              active_fact_count: 1,
              edge_count: 1,
              updated_at: "2026-12-20T08:00:00Z",
            },
            {
              entity_id: "ent-dec",
              canonical_name: "Decision: Two-Tier Runtime",
              entity_type: "obligation",
              category: WikiCategory.Decisions,
              active_fact_count: 1,
              edge_count: 0,
              updated_at: "2026-12-20T08:00:00Z",
            },
          ],
          total: 4,
          category_counts: { People: 1, Projects: 1, Repos: 1, Decisions: 1 },
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/graph")) {
      return new Response(
        JSON.stringify({
          nodes: [],
          edges: [
            {
              source_entity_id: "ent-alice",
              target_entity_id: "ent-apollo",
              source_entity_name: "Alice Chen",
              target_entity_name: "Project Apollo",
              source_category: WikiCategory.People,
              target_category: WikiCategory.Projects,
              predicate: "works_on",
              evidence_count: 2,
              fact_ids: ["fact-link-1", "fact-link-2"],
            },
          ],
          category_counts: { People: 1, Projects: 1, Repos: 1, Decisions: 1 },
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/entities/ent-alice/facts/fact-role") && method === "PATCH") {
      const parsed = JSON.parse(body || "{}") as { value_text?: string };
      aliceRoleValue = parsed.value_text || aliceRoleValue;
      aliceRoleRev += 1;
      return new Response(
        JSON.stringify({
          status: "updated",
          fact_id: "fact-role",
          superseded_fact_id: "fact-role-old",
          receipt_ref: "aud-1",
          page: {
            entity_id: "ent-alice",
            canonical_name: "Alice Chen",
            entity_type: "person",
            category: WikiCategory.People,
            markdown: `# Alice Chen\n\n- ${aliceRoleValue} — [source: \`operator\` / \`op-1\`]`,
            facts: [
              {
                fact_id: "fact-role",
                entity_id: "ent-alice",
                predicate: "role",
                value_text: aliceRoleValue,
                object_entity_id: null,
                object_entity_name: null,
                status: "active",
                revision: aliceRoleRev,
                operator_edited: true,
                superseded_by_fact_id: null,
                citations: [
                  {
                    source_kind: "connector_item",
                    source_id: "ev-slack-7",
                    excerpt: "Alice works as Principal Architect",
                  },
                ],
              },
            ],
            history: [
              {
                fact_id: "fact-role-old",
                entity_id: "ent-alice",
                predicate: "role",
                value_text: "Staff Engineer",
                object_entity_id: null,
                object_entity_name: null,
                status: "superseded",
                revision: 1,
                operator_edited: false,
                superseded_by_fact_id: "fact-role",
                citations: [],
              },
            ],
            neighbors: [
              {
                source_entity_id: "ent-alice",
                target_entity_id: "ent-apollo",
                source_entity_name: "Alice Chen",
                target_entity_name: "Project Apollo",
                source_category: WikiCategory.People,
                target_category: WikiCategory.Projects,
                predicate: "works_on",
                evidence_count: 2,
                fact_ids: ["fact-link-1", "fact-link-2"],
              },
            ],
            content_digest: "d".repeat(64),
          },
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/entities/ent-alice/facts/fact-role") && method === "DELETE") {
      aliceRoleActive = false;
      return new Response(
        JSON.stringify({
          status: "retracted",
          fact_id: "fact-role",
          receipt_ref: "aud-2",
          page: {
            entity_id: "ent-alice",
            canonical_name: "Alice Chen",
            entity_type: "person",
            category: WikiCategory.People,
            markdown: "# Alice Chen\n\n_No active verified facts._",
            facts: [],
            history: [],
            neighbors: [],
            content_digest: "e".repeat(64),
          },
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/entities/ent-alice")) {
      return new Response(
        JSON.stringify({
          entity_id: "ent-alice",
          canonical_name: "Alice Chen",
          entity_type: "person",
          category: WikiCategory.People,
          markdown: `# Alice Chen\n\n- ${aliceRoleValue} — [source: \`connector_item\` / \`ev-slack-7\`]`,
          facts: aliceRoleActive
            ? [
                {
                  fact_id: "fact-role",
                  entity_id: "ent-alice",
                  predicate: "role",
                  value_text: aliceRoleValue,
                  object_entity_id: null,
                  object_entity_name: null,
                  status: "active",
                  revision: aliceRoleRev,
                  operator_edited: false,
                  superseded_by_fact_id: null,
                  citations: [
                    {
                      source_kind: "connector_item",
                      source_id: "ev-slack-7",
                      excerpt: "Alice works as Staff Engineer",
                    },
                  ],
                },
              ]
            : [],
          history: [],
          neighbors: [
            {
              source_entity_id: "ent-alice",
              target_entity_id: "ent-apollo",
              source_entity_name: "Alice Chen",
              target_entity_name: "Project Apollo",
              source_category: WikiCategory.People,
              target_category: WikiCategory.Projects,
              predicate: "works_on",
              evidence_count: 2,
              fact_ids: ["fact-link-1", "fact-link-2"],
            },
          ],
          content_digest: "c".repeat(64),
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/entities/ent-apollo")) {
      return new Response(
        JSON.stringify({
          entity_id: "ent-apollo",
          canonical_name: "Project Apollo",
          entity_type: "project",
          category: WikiCategory.Projects,
          markdown: "# Project Apollo\n\n- Active release milestone",
          facts: [],
          history: [],
          neighbors: [],
          content_digest: "f".repeat(64),
        }),
        { status: 200 },
      );
    }

    if (path.startsWith("/api/memory/wiki/entities/ent-repo")) {
      return new Response(
        JSON.stringify({
          entity_id: "ent-repo",
          canonical_name: "seraph-quest/seraph",
          entity_type: "project",
          category: WikiCategory.Repos,
          markdown: "# seraph-quest/seraph\n",
          facts: [],
          history: [],
          neighbors: [],
          content_digest: "9".repeat(64),
        }),
        { status: 200 },
      );
    }

    if (path === "/api/skills/drafts" && method === "GET") {
      return new Response(
        JSON.stringify({
          drafts: [
            {
              draft_id: "sd-1",
              skill_name: "PR Triage",
              file_name: "pr-triage.md",
              description: "Summarize PR risk and test gaps",
              provenance_trace_id: "trace-pr-42",
              required_permissions: ["network", "sandbox_execution"],
              declared_permissions: ["network", "sandbox_execution"],
              elevated_permissions: ["sandbox_execution"],
              requires_tools: ["web_search"],
              draft_content:
                "---\nname: PR Triage\ndescription: Summarize PR risk\nrequired_permissions: [network]\nprovenance_trace_id: trace-pr-42\n---\n\n1. Inspect diff.\n",
              unified_diff:
                "--- a/skills/pr-triage.md\n+++ b/skills/pr-triage.md\n@@ -1,2 +1,3 @@\n-Old line\n+New <script>alert(1)</script> line\n",
              is_update: true,
              status: skillDraftStatus,
              revision: 1,
              draft_digest: "a".repeat(64),
              created_at: "2026-12-20T08:00:00Z",
              updated_at: "2026-12-20T08:00:00Z",
            },
          ],
        }),
        { status: 200 },
      );
    }

    if (path === "/api/skills/drafts/sd-1/activate" && method === "POST") {
      skillDraftStatus = SkillDraftStatus.Activated;
      return new Response(JSON.stringify({ status: "activated" }), { status: 200 });
    }

    if (path === "/api/skills/drafts/sd-1/reject" && method === "POST") {
      skillDraftStatus = SkillDraftStatus.Rejected;
      return new Response(JSON.stringify({ status: "rejected" }), { status: 200 });
    }

    if (path === "/api/memory/dreaming/judgment-rules" && method === "GET") {
      return new Response(
        JSON.stringify({
          drafts: [
            {
              draft_id: "jr-1",
              clue_kind: "approval_denial",
              scope: "approval:shell_exec",
              proposed_rule_text: "Avoid proposing approval:shell_exec without explicit operator request.",
              accepted_rule_text: ruleAcceptedText,
              evidence_ids: ["approval_denial:1", "approval_denial:2"],
              clue_count: 2,
              status: ruleDraftStatus,
              revision: ruleDraftRev,
              preview_digest: "b".repeat(64),
              active_memory_id: ruleDraftStatus === JudgmentRuleStatus.Accepted ? "mem-rule-1" : null,
              created_at: "2026-12-20T08:00:00Z",
              updated_at: "2026-12-20T08:00:00Z",
            },
          ],
        }),
        { status: 200 },
      );
    }

    if (path === "/api/memory/dreaming/judgment-rules/draft" && method === "POST") {
      return new Response(JSON.stringify({ drafts: [], count: 1 }), { status: 200 });
    }

    if (path === "/api/memory/dreaming/judgment-rules/jr-1/transition" && method === "POST") {
      const parsed = JSON.parse(body || "{}") as { action?: string; edited_rule_text?: string };
      ruleDraftRev += 1;
      if (parsed.action === "accept") {
        ruleDraftStatus = JudgmentRuleStatus.Accepted;
        ruleAcceptedText = "Avoid proposing approval:shell_exec without explicit operator request.";
      } else if (parsed.action === "edit_and_accept") {
        ruleDraftStatus = JudgmentRuleStatus.Accepted;
        ruleAcceptedText = parsed.edited_rule_text ?? null;
      } else if (parsed.action === "reject") {
        ruleDraftStatus = JudgmentRuleStatus.Rejected;
      } else if (parsed.action === "revert") {
        ruleDraftStatus = JudgmentRuleStatus.Reverted;
      }
      return new Response(JSON.stringify({ status: ruleDraftStatus }), { status: 200 });
    }

    // Fallback responses for CodexView / ArmoryView wrapper smoke checks.
    if (path.startsWith("/api/user/profile")) {
      return new Response(JSON.stringify({ name: "Pawel", soul_sections: {} }), { status: 200 });
    }
    if (path.startsWith("/api/memory/records")) {
      return new Response(JSON.stringify({ records: [] }), { status: 200 });
    }
    if (path.startsWith("/api/memory/fact-proposals")) {
      return new Response(JSON.stringify({ proposals: [] }), { status: 200 });
    }
    if (path.startsWith("/api/coach/journal/records")) {
      return new Response(JSON.stringify([]), { status: 200 });
    }
    if (path.startsWith("/api/memory/providers")) {
      return new Response(JSON.stringify({ providers: [] }), { status: 200 });
    }
    if (path.startsWith("/api/reports/end-of-day")) {
      return new Response(JSON.stringify({ items: [] }), { status: 200 });
    }
    if (path === "/api/memory/dreaming/status") {
      return new Response(
        JSON.stringify({
          has_run: false,
          episode_id: null,
          last_run_at: null,
          summary: null,
          sources: {},
          stored_count: 0,
          created_count: 0,
          merged_count: 0,
          capability_suggestions: [],
        }),
        { status: 200 },
      );
    }
    if (path === "/api/memory/task-proposals") {
      return new Response(JSON.stringify({ proposals: [] }), { status: 200 });
    }
    if (path === "/api/mcp/servers") {
      return new Response(JSON.stringify({ servers: {} }), { status: 200 });
    }
    if (path === "/api/mcp/plugins-config") {
      return new Response(JSON.stringify({ exists: true, config: { mcp_servers: {} } }), { status: 200 });
    }
    if (path === "/api/skills" || path === "/api/skills/diagnostics") {
      return new Response(
        JSON.stringify({ skills: [], load_errors: [], loaded_count: 0, error_count: 0 }),
        { status: 200 },
      );
    }
    if (path === "/api/capabilities/overview") {
      return new Response(JSON.stringify({ starter_packs: [] }), { status: 200 });
    }
    if (path === "/api/nodes/mesh") {
      return new Response(
        JSON.stringify({ generated_at: "2026-12-20T08:00:00Z", online_count: 0, total_count: 0, nodes: [] }),
        { status: 200 },
      );
    }
    return new Response(JSON.stringify({}), { status: 404 });
  });

  const bridge: SeraphHostBridge = {
    platform: paired ? HostPlatform.TauriIos : HostPlatform.TauriMacos,
    audioOwnership: AudioOwnership.Native,
    getSnapshot: () => ({
      messages: [],
      sessions: [],
      sessionId: null,
      connected: true,
      busy: false,
      runtimeStatus: { ready: true, label: "Ready" },
      theme: ThemeMode.Night,
      speakEnabled: false,
      voiceState: CompanionState.Idle,
      voiceRms: 0,
      partialTranscript: "",
      voiceError: null,
    }),
    subscribe: () => () => {},
    sendMessage: async () => {},
    newSession: () => {},
    selectSession: async () => {},
    setTheme: () => {},
    setSpeakEnabled: async () => {},
    startVoiceInput: async () => {},
    stopVoiceInput: async () => {},
    bargeIn: async () => {},
    expandToConsole: async () => {},
    hideHud: async () => {},
    apiFetch,
    refreshRuntimeStatus: async () => {},
    ...(paired
      ? {
          getMobilePairingStatus: async () => ({
            configured: true,
            origin: "https://jupyter.tailc2cf6a.ts.net",
            pairing_id_prefix: "pair1",
          }),
        }
      : {}),
  };

  return { bridge, calls };
}

describe("EntityWikiTab & SkillDiffReviewer (Release 3 S5)", () => {
  it("browses Entity Wiki categories, displays citations and neighbors, edits a fact, and forgets with confirmation", async () => {
    const { bridge, calls } = makeS5Bridge();
    render(<EntityWikiTab bridge={bridge} mobileLocked={false} />);

    const pagePanel = await screen.findByTestId("entity-wiki-page");
    expect(within(pagePanel).getByText("Alice Chen")).toBeInTheDocument();
    expect(within(pagePanel).getByText("Staff Engineer")).toBeInTheDocument();
    expect(within(pagePanel).getByText(/connector_item \/ ev-slack-7/)).toBeInTheDocument();
    expect(within(pagePanel).getByText(/Alice works as Staff Engineer/)).toBeInTheDocument();

    // Graph neighbors panel displays linked Project Apollo edge with evidence count.
    const neighborsPanel = await screen.findByTestId("entity-wiki-neighbors");
    expect(within(neighborsPanel).getByText(/works_on/)).toBeInTheDocument();
    expect(within(neighborsPanel).getByText(/2 citations/)).toBeInTheDocument();

    // Edit fact inline -> PATCH with expected_revision.
    const factCard = screen.getByTestId("wiki-fact-fact-role");
    fireEvent.click(within(factCard).getByRole("button", { name: "Edit" }));
    const editInput = within(factCard).getByLabelText("Edit wiki fact value");
    fireEvent.change(editInput, { target: { value: "Principal Architect" } });
    fireEvent.click(within(factCard).getByRole("button", { name: "Save Edit" }));

    await waitFor(() => {
      const patchCall = calls.find((c) => c.method === "PATCH" && c.path.includes("/facts/fact-role"));
      expect(patchCall).toBeTruthy();
      expect(JSON.parse(patchCall!.body || "{}")).toMatchObject({
        value_text: "Principal Architect",
        expected_revision: 1,
      });
    });
    expect(within(pagePanel).getByText("Principal Architect")).toBeInTheDocument();

    // Forget requires explicit confirmation before issuing DELETE.
    fireEvent.click(within(screen.getByTestId("wiki-fact-fact-role")).getByRole("button", { name: "Forget" }));
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Confirm Forget" }));

    await waitFor(() => {
      expect(
        calls.some((c) => c.method === "DELETE" && c.path.includes("/facts/fact-role?expected_revision=2")),
      ).toBe(true);
    });
    // Default view is Graph + Entity Page split view; switch to List for directory checks.
    expect(await screen.findByTestId("knowledge-graph-canvas-root")).toBeInTheDocument();
    expect(screen.getByTestId("entity-wiki-view-graph")).toHaveAttribute("aria-selected", "true");
    fireEvent.click(screen.getByTestId("entity-wiki-view-list"));

    // Sidebar active_fact_count refreshes after DELETE without manual reload.
    await waitFor(() => {
      const list = screen.getByTestId("entity-wiki-list");
      expect(within(list).getByText("0 facts")).toBeInTheDocument();
    });

    // Category filter switches to Repos.
    fireEvent.click(screen.getByRole("tab", { name: /Repos/ }));
    await waitFor(() => {
      expect(calls.some((c) => c.path === "/api/memory/wiki/entities?category=Repos")).toBe(true);
    });
  });

  it("renders SKILL.md diffs & nightly judgment rules with pure React text and executes Accept/Edit/Reject/Revert", async () => {
    const { bridge, calls } = makeS5Bridge();
    const onSkillActivated = vi.fn();
    render(<SkillDiffReviewer bridge={bridge} mobileLocked={false} onSkillActivated={onSkillActivated} />);

    const skillCard = await screen.findByTestId("skill-draft-sd-1");
    expect(within(skillCard).getByText(/PR Triage/)).toBeInTheDocument();
    expect(within(skillCard).getByText(/trace: trace-pr-42/)).toBeInTheDocument();
    expect(within(skillCard).getByText("network")).toBeInTheDocument();
    expect(within(skillCard).getByText("Elevated: sandbox_execution")).toBeInTheDocument();

    // Diff is rendered as pure React text (script tag stays escaped literal text, never executed HTML).
    const diffBox = screen.getByTestId("skill-draft-diff-sd-1");
    expect(diffBox.textContent).toContain("+New <script>alert(1)</script> line");
    expect(diffBox.querySelector("script")).toBeNull();

    // Edit & Accept SKILL.md draft.
    fireEvent.click(within(skillCard).getByRole("button", { name: "Edit" }));
    const editor = within(skillCard).getByLabelText("Edit SKILL.md draft");
    const editedSkill =
      "---\nname: PR Triage\ndescription: Refined PR check\nrequired_permissions: [network]\nprovenance_trace_id: trace-pr-42\n---\n\n1. Inspect diff carefully.\n";
    fireEvent.change(editor, { target: { value: editedSkill } });
    fireEvent.click(within(skillCard).getByRole("button", { name: "Save & Accept" }));

    await waitFor(() => {
      const actCall = calls.find((c) => c.path === "/api/skills/drafts/sd-1/activate" && c.method === "POST");
      expect(actCall).toBeTruthy();
      expect(JSON.parse(actCall!.body || "{}")).toEqual({
        expected_revision: 1,
        edited_content: editedSkill,
      });
      expect(onSkillActivated).toHaveBeenCalledTimes(1);
    });

    // Judgment Rule: Edit & Accept -> then Revert (always sending expected_preview_digest).
    const ruleCard = await screen.findByTestId("judgment-rule-jr-1");
    expect(within(ruleCard).getByText(/approval_denial:1, approval_denial:2/)).toBeInTheDocument();
    fireEvent.click(within(ruleCard).getByRole("button", { name: "Edit" }));
    const ruleInput = within(ruleCard).getByLabelText("Edit judgment rule text");
    fireEvent.change(ruleInput, { target: { value: "Never suggest shell_exec during deep focus." } });
    fireEvent.click(within(ruleCard).getByRole("button", { name: "Save & Accept" }));

    await waitFor(() => {
      const editCall = calls.find(
        (c) => c.path === "/api/memory/dreaming/judgment-rules/jr-1/transition" && c.method === "POST",
      );
      expect(editCall).toBeTruthy();
      expect(JSON.parse(editCall!.body || "{}")).toEqual({
        action: "edit_and_accept",
        expected_revision: 1,
        expected_preview_digest: "b".repeat(64),
        edited_rule_text: "Never suggest shell_exec during deep focus.",
      });
    });

    const revertBtn = await within(screen.getByTestId("judgment-rule-jr-1")).findByRole("button", {
      name: "Revert Rule",
    });
    fireEvent.click(revertBtn);
    await waitFor(() => {
      const revertCall = calls.find(
        (c) =>
          c.path === "/api/memory/dreaming/judgment-rules/jr-1/transition"
          && c.method === "POST"
          && JSON.parse(c.body || "{}").action === "revert",
      );
      expect(revertCall).toBeTruthy();
      expect(JSON.parse(revertCall!.body || "{}")).toEqual({
        action: "revert",
        expected_revision: 2,
        expected_preview_digest: "b".repeat(64),
      });
    });
  });

  it("wires EntityWikiTab inside CodexView and SkillDiffReviewer inside ArmoryView while failing closed on mobile", async () => {
    // SkillDiffReviewer defaults to mobileLocked=true (fail closed).
    const defaultLocked = makeS5Bridge({ paired: false });
    const { unmount: unmountLocked } = render(<SkillDiffReviewer bridge={defaultLocked.bridge} />);
    expect(screen.queryByTestId("skill-diff-reviewer")).not.toBeInTheDocument();
    expect(defaultLocked.calls).toEqual([]);
    unmountLocked();

    const desktop = makeS5Bridge({ paired: false });
    const { unmount } = render(<CodexView bridge={desktop.bridge} />);

    const wikiTabBtn = await screen.findByRole("tab", { name: "Entity Wiki" });
    fireEvent.click(wikiTabBtn);
    expect(await screen.findByTestId("entity-wiki-tab")).toBeInTheDocument();
    unmount();

    // Paired mobile CodexView hides Entity Wiki tab and never fetches /api/memory/wiki/*.
    const codexMobile = makeS5Bridge({ paired: true });
    const { unmount: unmountCodexMobile } = render(<CodexView bridge={codexMobile.bridge} />);
    await waitFor(() => {
      expect(screen.queryByRole("tab", { name: "Entity Wiki" })).not.toBeInTheDocument();
    });
    expect(codexMobile.calls.some((c) => c.path.includes("/api/memory/wiki/"))).toBe(false);
    unmountCodexMobile();

    const armoryDesktop = makeS5Bridge({ paired: false });
    const { unmount: unmountArmory } = render(
      <ArmoryView bridge={armoryDesktop.bridge} currentTheme={ThemeMode.Night} />,
    );
    fireEvent.click(screen.getByTestId("system-tab-skills"));
    expect(await screen.findByTestId("skill-diff-reviewer")).toBeInTheDocument();
    unmountArmory();

    const armoryMobile = makeS5Bridge({ paired: true });
    render(<ArmoryView bridge={armoryMobile.bridge} currentTheme={ThemeMode.Night} />);
    fireEvent.click(screen.getByTestId("system-tab-skills"));
    await waitFor(() => {
      expect(screen.queryByTestId("skill-diff-reviewer")).not.toBeInTheDocument();
    });
    expect(armoryMobile.calls.some((c) => c.path.includes("/api/skills/drafts"))).toBe(false);
  });

  it("shows account ownership setup guidance on 403 ownership_proof_required and sign-in message on 401", async () => {
    const ownershipBridge = makeS5Bridge().bridge;
    ownershipBridge.apiFetch = vi.fn(async (path: string) => {
      if (path === "/api/skills/drafts" || path === "/api/memory/dreaming/judgment-rules") {
        return new Response(
          JSON.stringify({ detail: { code: "ownership_proof_required", message: "Ownership proof required" } }),
          { status: 403, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response("{}", { status: 404 });
    });

    const { unmount } = render(<SkillDiffReviewer bridge={ownershipBridge} mobileLocked={false} />);
    const ownershipAlert = await screen.findByRole("alert");
    expect(ownershipAlert).toHaveTextContent("Account ownership setup required (Settings -> Security).");
    expect(ownershipAlert).not.toHaveTextContent("Operator sign-in required");
    unmount();

    const unauthBridge = makeS5Bridge().bridge;
    unauthBridge.apiFetch = vi.fn(async () => new Response(JSON.stringify({ detail: "Unauthorized" }), { status: 401 }));
    render(<SkillDiffReviewer bridge={unauthBridge} mobileLocked={false} />);
    const unauthAlert = await screen.findByRole("alert");
    expect(unauthAlert).toHaveTextContent("Operator sign-in required for SKILL.md drafts (HTTP 401).");
  });
});

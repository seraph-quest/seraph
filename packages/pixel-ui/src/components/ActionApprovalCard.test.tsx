import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import {
  AudioOwnership,
  CompanionState,
  GrantScope,
  HostPlatform,
  LowRiskActionKind,
  MessageKind,
  ThemeMode,
  WriteRiskTier,
  type ActionApprovalCardPayload,
} from "../types";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import { ActionApprovalCard, formatTruncatedDigest, isLowRiskGrantEligible } from "./ActionApprovalCard";
import { SanctumView } from "../views/SanctumView";

const SAMPLE_DIGEST = "a1b2c3d4e5f60718293a4b5c6d7e8f90112233445566778899aabbccddeeff00";

function makeCard(overrides: Partial<ActionApprovalCardPayload> = {}): ActionApprovalCardPayload {
  return {
    card_id: "card:slack-1",
    connector_id: "slack",
    action_kind: "slack.message.post",
    risk_tier: WriteRiskTier.ExternalMutation,
    grant_scope: GrantScope.ExactPayloadOnce,
    recipient_summary: "#engineering",
    subject_or_target: "C_ENG (thread 1734567000.000001)",
    payload_preview: '{\n  "channel": "C_ENG",\n  "text": "Release 3 S2 ready."\n}',
    payload_digest: SAMPLE_DIGEST,
    approval_id: "approval-slack-1",
    job_id: "governed-write:job-1",
    readback_supported: true,
    reversible: false,
    ...overrides,
  };
}

function makeSnapshot(overrides: Partial<ChatSnapshot> = {}): ChatSnapshot {
  return {
    messages: [],
    sessions: [],
    sessionId: "sess-1",
    connected: true,
    busy: false,
    runtimeStatus: { ready: true, label: "Ready" },
    theme: ThemeMode.Paper,
    speakEnabled: false,
    voiceState: CompanionState.Idle,
    voiceRms: 0,
    partialTranscript: "",
    voiceError: null,
    ...overrides,
  };
}

function makeBridge(
  apiFetch: SeraphHostBridge["apiFetch"],
  overrides: Partial<SeraphHostBridge> = {},
): SeraphHostBridge {
  return {
    platform: HostPlatform.Web,
    audioOwnership: AudioOwnership.WebFallback,
    getSnapshot: () => makeSnapshot(),
    subscribe: () => () => {},
    apiFetch,
    sendMessage: vi.fn(async () => {}),
    newSession: vi.fn(),
    selectSession: vi.fn(async () => {}),
    setTheme: vi.fn(),
    setSpeakEnabled: vi.fn(async () => {}),
    startVoiceInput: vi.fn(async () => {}),
    stopVoiceInput: vi.fn(async () => {}),
    bargeIn: vi.fn(async () => {}),
    refreshRuntimeStatus: vi.fn(async () => {}),
    ...overrides,
  };
}

describe("ActionApprovalCard", () => {
  it("renders recipient, target, exact payload preview, risk badge, truncated digest, and fires callbacks", () => {
    const onApprove = vi.fn();
    const onDiscard = vi.fn();
    const card = makeCard();

    render(<ActionApprovalCard card={card} onApprove={onApprove} onDiscard={onDiscard} />);

    expect(screen.getByTestId("action-approval-card")).toBeInTheDocument();
    expect(screen.getByText("Slack")).toBeInTheDocument();
    expect(screen.getByTestId("action-approval-risk-badge")).toHaveTextContent("External Mutation");
    expect(screen.getByTestId("action-approval-scope-badge")).toHaveTextContent("Exact Approval (Once)");
    expect(screen.getByTestId("action-approval-recipient")).toHaveTextContent("#engineering");
    expect(screen.getByTestId("action-approval-target")).toHaveTextContent("C_ENG");
    expect(screen.getByTestId("action-approval-payload-preview")).toHaveTextContent("Release 3 S2 ready.");
    expect(screen.getByTestId("action-approval-digest")).toHaveTextContent(formatTruncatedDigest(SAMPLE_DIGEST));
    expect(screen.getByTestId("action-approval-digest")).toHaveAttribute("data-payload-digest", SAMPLE_DIGEST);

    fireEvent.click(screen.getByRole("button", { name: /Approve & Send/i }));
    expect(onApprove).toHaveBeenCalledTimes(1);
    expect(onApprove).toHaveBeenCalledWith(card);

    fireEvent.click(screen.getByRole("button", { name: /Discard/i }));
    expect(onDiscard).toHaveBeenCalledTimes(1);
    expect(onDiscard).toHaveBeenCalledWith(card);
  });

  it("locks Approve & Send fail-closed on malformed digest and on mobile pairing lockout", () => {
    const onApprove = vi.fn();
    const onDiscard = vi.fn();

    const { rerender } = render(
      <ActionApprovalCard
        card={makeCard({ payload_digest: "not-a-valid-sha256" })}
        onApprove={onApprove}
        onDiscard={onDiscard}
      />,
    );
    expect(screen.getByTestId("action-approval-digest-error")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve & Send/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Discard/i })).not.toBeDisabled();

    rerender(
      <ActionApprovalCard
        card={makeCard({ risk_tier: WriteRiskTier.Destructive })}
        mobileLocked
        onApprove={onApprove}
        onDiscard={onDiscard}
      />,
    );
    expect(screen.getByTestId("action-approval-risk-badge")).toHaveTextContent("Destructive");
    expect(screen.getByTestId("action-approval-mobile-locked")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve & Send/i })).toBeDisabled();
    expect(screen.getByRole("button", { name: /Discard/i })).toBeDisabled();
  });

  it("wires inline ActionApprovalCard in SanctumView single chat and submits exact payload_digest", async () => {
    const card = makeCard({
      connector_id: "m365",
      action_kind: "m365.mail.send",
      recipient_summary: "alice@example.com",
      subject_or_target: "Weekly Sync",
    });
    const fetchCalls: Array<{ url: string; body: string | undefined }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      fetchCalls.push({ url, body: typeof init?.body === "string" ? init.body : undefined });
      if (url.startsWith("/api/approvals/pending")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url === `/api/approvals/${card.approval_id}/approve`) {
        return new Response(JSON.stringify({ status: "approved" }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    const snapshot = makeSnapshot({
      messages: [
        {
          id: "msg-approval-1",
          kind: MessageKind.Approval,
          content: "Approve M365 email send?",
          timestamp: Date.now(),
          approvalId: card.approval_id,
          toolName: "governed_write.execute",
          actionApprovalCard: card,
        },
      ],
    });

    render(<SanctumView bridge={makeBridge(apiFetch)} snapshot={snapshot} />);
    expect(screen.getByTestId("inline-approval-card")).toBeInTheDocument();
    expect(screen.getByText("Microsoft 365")).toBeInTheDocument();
    expect(screen.getByTestId("action-approval-recipient")).toHaveTextContent("alice@example.com");

    fireEvent.click(screen.getByRole("button", { name: /Approve & Send/i }));
    await waitFor(() => {
      const approveCall = fetchCalls.find((c) => c.url === `/api/approvals/${card.approval_id}/approve`);
      expect(approveCall).toBeDefined();
      expect(JSON.parse(approveCall?.body ?? "{}")).toEqual({ payload_digest: SAMPLE_DIGEST });
    });
  });

  it("submits Discard to /deny from inline SanctumView ActionApprovalCard", async () => {
    const card = makeCard();
    const fetchCalls: Array<{ url: string; method?: string }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      fetchCalls.push({ url, method: init?.method });
      if (url.startsWith("/api/approvals/pending")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      return new Response(JSON.stringify({ status: "denied" }), { status: 200 });
    });

    const snapshot = makeSnapshot({
      messages: [
        {
          id: "msg-approval-discard",
          kind: MessageKind.Approval,
          content: "Approve Slack post?",
          timestamp: Date.now(),
          approvalId: card.approval_id,
          toolName: "governed_write.execute",
          actionApprovalCard: card,
        },
      ],
    });

    render(<SanctumView bridge={makeBridge(apiFetch)} snapshot={snapshot} />);
    fireEvent.click(screen.getByRole("button", { name: /Discard/i }));
    await waitFor(() => {
      expect(fetchCalls.some((c) => c.url === `/api/approvals/${card.approval_id}/deny` && c.method === "POST")).toBe(
        true,
      );
    });
  });

  it("rejects uppercase SHA-256 hex digest fail-closed (matches backend case-sensitive compare_digest)", () => {
    render(
      <ActionApprovalCard
        card={makeCard({ payload_digest: SAMPLE_DIGEST.toUpperCase() })}
        onApprove={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );
    expect(screen.getByTestId("action-approval-digest-error")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve & Send/i })).toBeDisabled();
  });

  it("renders ActionApprovalCard for pending governed_write.execute row from /api/approvals/pending and never shows a blind Approve fallback", async () => {
    const card = makeCard({
      approval_id: "approval-pending-1",
      recipient_summary: "C_ENG",
      subject_or_target: "C_ENG",
    });
    const fetchCalls: Array<{ url: string; body: string | undefined }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      fetchCalls.push({ url, body: typeof init?.body === "string" ? init.body : undefined });
      if (url.startsWith("/api/approvals/pending")) {
        return new Response(
          JSON.stringify([
            {
              id: card.approval_id,
              tool_name: "governed_write.execute",
              risk_level: "high",
              summary: "Approve exact slack write?",
              action_approval_card: card,
            },
            {
              id: "approval-missing-card",
              tool_name: "governed_write.execute",
              risk_level: "high",
              summary: "Card omitted fallback",
            },
          ]),
          { status: 200 },
        );
      }
      if (url === `/api/approvals/${card.approval_id}/approve`) {
        return new Response(JSON.stringify({ status: "approved" }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(<SanctumView bridge={makeBridge(apiFetch)} snapshot={makeSnapshot()} />);
    await waitFor(() => {
      expect(screen.getByTestId("action-approval-card")).toBeInTheDocument();
    });
    // Row without action_approval_card must show "Review in Settings", never a blind "Approve".
    expect(screen.getByRole("button", { name: /Review in Settings/i })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Approve$/i })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Approve & Send/i }));
    await waitFor(() => {
      const approveCall = fetchCalls.find((c) => c.url === `/api/approvals/${card.approval_id}/approve`);
      expect(approveCall).toBeDefined();
      expect(JSON.parse(approveCall?.body ?? "{}")).toEqual({ payload_digest: SAMPLE_DIGEST });
    });
  });

  it("scopes approval errors strictly per approvalId so sibling cards do not display each other's errors", async () => {
    const cardA = makeCard({ card_id: "card:a", approval_id: "approval-a" });
    const cardB = makeCard({ card_id: "card:b", approval_id: "approval-b" });
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input) => {
      const url = String(input);
      if (url.startsWith("/api/approvals/pending")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url === "/api/approvals/approval-a/approve") {
        return new Response(JSON.stringify({ detail: "mismatch" }), { status: 409 });
      }
      return new Response(JSON.stringify({ status: "approved" }), { status: 200 });
    });

    const snapshot = makeSnapshot({
      messages: [
        {
          id: "msg-a",
          kind: MessageKind.Approval,
          content: "Approve A?",
          timestamp: Date.now(),
          approvalId: cardA.approval_id,
          toolName: "governed_write.execute",
          actionApprovalCard: cardA,
        },
        {
          id: "msg-b",
          kind: MessageKind.Approval,
          content: "Approve B?",
          timestamp: Date.now(),
          approvalId: cardB.approval_id,
          toolName: "governed_write.execute",
          actionApprovalCard: cardB,
        },
      ],
    });

    render(<SanctumView bridge={makeBridge(apiFetch)} snapshot={snapshot} />);
    const approveButtons = screen.getAllByRole("button", { name: /Approve & Send/i });
    expect(approveButtons).toHaveLength(2);

    fireEvent.click(approveButtons[0]);
    await waitFor(() => {
      const alerts = screen.getAllByRole("alert");
      expect(alerts).toHaveLength(1);
      expect(alerts[0]).toHaveTextContent("Approval approve failed (409).");
    });
  });

  it("hides session-grant opt-in for non-low-risk or non-allowlisted actions", () => {
    const externalCard = makeCard();
    const destructiveCard = makeCard({ risk_tier: WriteRiskTier.Destructive });
    const nonAllowlistedLowCard = makeCard({
      risk_tier: WriteRiskTier.LowRiskReversible,
      action_kind: "remote_provider_draft",
    });

    expect(isLowRiskGrantEligible(externalCard)).toBe(false);
    expect(isLowRiskGrantEligible(destructiveCard)).toBe(false);
    expect(isLowRiskGrantEligible(nonAllowlistedLowCard)).toBe(false);

    const { rerender } = render(
      <ActionApprovalCard card={externalCard} onApprove={vi.fn()} onDiscard={vi.fn()} />,
    );
    expect(screen.queryByTestId("action-approval-session-grant-checkbox")).not.toBeInTheDocument();

    rerender(
      <ActionApprovalCard card={nonAllowlistedLowCard} onApprove={vi.fn()} onDiscard={vi.fn()} />,
    );
    expect(screen.queryByTestId("action-approval-session-grant-checkbox")).not.toBeInTheDocument();
  });

  it("renders session-grant opt-in and conditional note_vault_root input for low-risk cards", () => {
    const onApprove = vi.fn();
    const noteCard = makeCard({
      connector_id: "local",
      action_kind: LowRiskActionKind.BoundedLocalNoteAppend,
      risk_tier: WriteRiskTier.LowRiskReversible,
      grant_scope: GrantScope.ExactPayloadOnce,
      reversible: true,
      readback_supported: false,
    });
    expect(isLowRiskGrantEligible(noteCard)).toBe(true);

    render(<ActionApprovalCard card={noteCard} onApprove={onApprove} onDiscard={vi.fn()} />);
    const checkbox = screen.getByTestId("action-approval-session-grant-checkbox");
    expect(checkbox).not.toBeChecked();
    expect(screen.getByText("Remember low-risk reversible actions for this session")).toBeInTheDocument();
    expect(screen.queryByTestId("action-approval-note-vault-root-input")).not.toBeInTheDocument();

    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    const rootInput = screen.getByTestId("action-approval-note-vault-root-input");
    const approveBtn = screen.getByRole("button", { name: /^Approve$/i });
    expect(approveBtn).toBeDisabled();

    fireEvent.change(rootInput, { target: { value: "/Users/operator/notes" } });
    expect(approveBtn).not.toBeDisabled();

    fireEvent.click(approveBtn);
    expect(onApprove).toHaveBeenCalledWith(noteCard, {
      activateSessionGrant: true,
      allowedActions: [LowRiskActionKind.BoundedLocalNoteAppend],
      noteVaultRoot: "/Users/operator/notes",
    });
  });

  it("forwards activate_session_grant in SanctumView, shows active badge, and revokes via DELETE", async () => {
    const card = makeCard({
      approval_id: "approval-low-1",
      connector_id: "local",
      action_kind: LowRiskActionKind.LocalUnsentDraft,
      risk_tier: WriteRiskTier.LowRiskReversible,
      grant_scope: GrantScope.ExactPayloadOnce,
      reversible: true,
      readback_supported: false,
    });
    const fetchCalls: Array<{ url: string; method?: string; body?: string }> = [];
    let grantActive = false;
    const grantMeta = {
      grant_id: "slrg:abc123",
      grant_scope: GrantScope.SessionLowRisk,
      risk_tier: WriteRiskTier.LowRiskReversible,
      owner_principal_id: "operator:1",
      operator_session_id: "sess-1",
      allowed_actions: [LowRiskActionKind.LocalUnsentDraft],
      note_vault_root: null,
      max_append_bytes: 8192,
      granted_at: "2026-12-21T06:00:00+00:00",
    };

    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      fetchCalls.push({
        url,
        method: init?.method,
        body: typeof init?.body === "string" ? init.body : undefined,
      });
      if (url.startsWith("/api/approvals/pending")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url === "/api/approvals/session-grants" && (!init?.method || init.method === "GET")) {
        return new Response(
          JSON.stringify({ active: grantActive, grant: grantActive ? grantMeta : null }),
          { status: 200 },
        );
      }
      if (url === "/api/approvals/session-grants" && init?.method === "DELETE") {
        grantActive = false;
        return new Response(JSON.stringify({ revoked: true, active: false, grant: null }), {
          status: 200,
        });
      }
      if (url === `/api/approvals/${card.approval_id}/approve`) {
        grantActive = true;
        return new Response(
          JSON.stringify({ status: "approved", session_grant: grantMeta }),
          { status: 200 },
        );
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    const snapshot = makeSnapshot({
      messages: [
        {
          id: "msg-low-1",
          kind: MessageKind.Approval,
          content: "Stage local draft?",
          timestamp: Date.now(),
          approvalId: card.approval_id,
          toolName: "local_unsent_draft_tool",
          actionApprovalCard: card,
        },
      ],
    });

    render(<SanctumView bridge={makeBridge(apiFetch)} snapshot={snapshot} />);
    expect(screen.queryByTestId("active-session-grant-badge")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("action-approval-session-grant-checkbox"));
    fireEvent.click(screen.getByRole("button", { name: /^Approve$/i }));

    await waitFor(() => {
      const approveCall = fetchCalls.find((c) => c.url === `/api/approvals/${card.approval_id}/approve`);
      expect(approveCall).toBeDefined();
      expect(JSON.parse(approveCall?.body ?? "{}")).toEqual({
        payload_digest: SAMPLE_DIGEST,
        activate_session_grant: true,
        allowed_actions: [LowRiskActionKind.LocalUnsentDraft],
      });
      expect(screen.getByTestId("active-session-grant-badge")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: /^Revoke$/i }));
    await waitFor(() => {
      expect(
        fetchCalls.some((c) => c.url === "/api/approvals/session-grants" && c.method === "DELETE"),
      ).toBe(true);
      expect(screen.queryByTestId("active-session-grant-badge")).not.toBeInTheDocument();
    });
  });

  it("resets opt-in state cleanly when card approval_id changes without stale checked state", () => {
    const cardA = makeCard({
      approval_id: "approval-low-a",
      connector_id: "local",
      action_kind: LowRiskActionKind.LocalUnsentDraft,
      risk_tier: WriteRiskTier.LowRiskReversible,
      reversible: true,
      readback_supported: false,
    });
    const cardB = makeCard({
      approval_id: "approval-low-b",
      connector_id: "local",
      action_kind: LowRiskActionKind.LocalUnsentDraft,
      risk_tier: WriteRiskTier.LowRiskReversible,
      reversible: true,
      readback_supported: false,
    });

    const { rerender } = render(
      <ActionApprovalCard card={cardA} onApprove={vi.fn()} onDiscard={vi.fn()} />,
    );
    fireEvent.click(screen.getByTestId("action-approval-session-grant-checkbox"));
    expect(screen.getByTestId("action-approval-session-grant-checkbox")).toBeChecked();

    rerender(<ActionApprovalCard card={cardB} onApprove={vi.fn()} onDiscard={vi.fn()} />);
    expect(screen.getByTestId("action-approval-session-grant-checkbox")).not.toBeChecked();
  });

  it("supports session-grant opt-in and note_vault_root on generic non-card pending approvals in SanctumView", async () => {
    const fetchCalls: Array<{ url: string; body?: string }> = [];
    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input, init) => {
      const url = String(input);
      fetchCalls.push({ url, body: typeof init?.body === "string" ? init.body : undefined });
      if (url.startsWith("/api/approvals/pending")) {
        return new Response(
          JSON.stringify([
            {
              id: "approval-generic-note-1",
              tool_name: "local_note_append_tool",
              risk_level: "low",
              risk_tier: WriteRiskTier.LowRiskReversible,
              grant_scope: GrantScope.ExactPayloadOnce,
              action_kind: LowRiskActionKind.BoundedLocalNoteAppend,
              summary: "Append daily note",
            },
          ]),
          { status: 200 },
        );
      }
      if (url === "/api/approvals/session-grants") {
        return new Response(JSON.stringify({ active: false, grant: null }), { status: 200 });
      }
      if (url === "/api/approvals/approval-generic-note-1/approve") {
        return new Response(JSON.stringify({ status: "approved" }), { status: 200 });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    render(<SanctumView bridge={makeBridge(apiFetch)} snapshot={makeSnapshot()} />);
    await waitFor(() => {
      expect(screen.getByTestId("action-approval-session-grant-checkbox")).toBeInTheDocument();
    });
    const checkbox = screen.getByTestId("action-approval-session-grant-checkbox");
    expect(checkbox).not.toBeChecked();

    fireEvent.click(checkbox);
    const approveBtn = screen.getByRole("button", { name: /^Approve$/i });
    expect(approveBtn).toBeDisabled();

    fireEvent.change(screen.getByTestId("action-approval-note-vault-root-input"), {
      target: { value: "/Users/operator/notes" },
    });
    expect(approveBtn).not.toBeDisabled();
    fireEvent.click(approveBtn);

    await waitFor(() => {
      const call = fetchCalls.find((c) => c.url === "/api/approvals/approval-generic-note-1/approve");
      expect(call).toBeDefined();
      expect(JSON.parse(call?.body ?? "{}")).toEqual({
        activate_session_grant: true,
        allowed_actions: [LowRiskActionKind.BoundedLocalNoteAppend],
        note_vault_root: "/Users/operator/notes",
      });
    });
  });

  it("clears active session grant badge on 401 and on mobile pairing activation", async () => {
    let grantStatus = 200;
    let paired = false;
    const grantMeta = {
      grant_id: "slrg:live-1",
      grant_scope: GrantScope.SessionLowRisk,
      risk_tier: WriteRiskTier.LowRiskReversible,
      owner_principal_id: "operator:1",
      operator_session_id: "sess-1",
      allowed_actions: [LowRiskActionKind.LocalUnsentDraft],
      note_vault_root: null,
      max_append_bytes: 8192,
      granted_at: "2026-12-21T06:00:00+00:00",
    };

    const apiFetch: SeraphHostBridge["apiFetch"] = vi.fn(async (input) => {
      const url = String(input);
      if (url.startsWith("/api/approvals/pending")) {
        return new Response(JSON.stringify([]), { status: 200 });
      }
      if (url === "/api/approvals/session-grants") {
        return grantStatus === 200
          ? new Response(JSON.stringify({ active: true, grant: grantMeta }), { status: 200 })
          : new Response(JSON.stringify({ detail: "unauthorized" }), { status: grantStatus });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });

    const bridge = makeBridge(apiFetch, {
      getMobilePairingStatus: vi.fn(async () => ({
        configured: paired,
        origin: paired ? "https://edge.example" : null,
        pairing_id_prefix: paired ? "pair" : null,
      })),
    });

    const { rerender } = render(<SanctumView bridge={bridge} snapshot={makeSnapshot()} />);
    await waitFor(() => {
      expect(screen.getByTestId("active-session-grant-badge")).toBeInTheDocument();
    });

    grantStatus = 401;
    rerender(
      <SanctumView
        bridge={bridge}
        snapshot={makeSnapshot({
          messages: [
            {
              id: "m1",
              kind: MessageKind.User,
              content: "refresh",
              timestamp: Date.now(),
            },
          ],
        })}
      />,
    );
    await waitFor(() => {
      expect(screen.queryByTestId("active-session-grant-badge")).not.toBeInTheDocument();
    });

    grantStatus = 200;
    paired = false;
    rerender(
      <SanctumView
        bridge={bridge}
        snapshot={makeSnapshot({
          messages: [
            {
              id: "m1",
              kind: MessageKind.User,
              content: "refresh",
              timestamp: Date.now(),
            },
            {
              id: "m2",
              kind: MessageKind.User,
              content: "again",
              timestamp: Date.now(),
            },
          ],
        })}
      />,
    );
    await waitFor(() => {
      expect(screen.getByTestId("active-session-grant-badge")).toBeInTheDocument();
    });

    paired = true;
    rerender(
      <SanctumView
        bridge={bridge}
        snapshot={makeSnapshot({
          messages: [
            {
              id: "m1",
              kind: MessageKind.User,
              content: "refresh",
              timestamp: Date.now(),
            },
            {
              id: "m2",
              kind: MessageKind.User,
              content: "again",
              timestamp: Date.now(),
            },
            {
              id: "m3",
              kind: MessageKind.User,
              content: "paired",
              timestamp: Date.now(),
            },
          ],
        })}
      />,
    );
    await waitFor(() => {
      expect(screen.queryByTestId("active-session-grant-badge")).not.toBeInTheDocument();
    });
  });
});

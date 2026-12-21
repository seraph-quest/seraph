import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  McpCardState,
  PixelIconName,
  ReviewedConnectionState,
  type CalendarConnectionItem,
  type ForgejoConnectionStatus,
  type GitHubActivityStatus,
  type MailConnectionItem,
  type MailReadConsentItem,
  type McpConnectorCard,
  type ReviewedConnectorItem,
  type TelegramOutboxSummary,
  type TelegramStatusSummary,
} from "../types";
import { humanizeError } from "../lib/humanErrors";
import { isMobilePairingActive, type SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface ConnectorsTabProps {
  bridge: SeraphHostBridge;
}

function makeIdempotencyKey(prefix: string): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

async function readApiError(resp: Response, fallback: string): Promise<string> {
  let detail = "";
  try {
    const body = (await resp.json()) as { detail?: unknown; message?: unknown };
    if (typeof body.detail === "string" && body.detail.trim()) {
      detail = body.detail.trim();
    } else if (typeof body.message === "string" && body.message.trim()) {
      detail = body.message.trim();
    } else if (body.detail && typeof body.detail === "object") {
      const code = (body.detail as { code?: unknown }).code;
      if (typeof code === "string" && code.trim()) {
        detail = `${fallback} (${code.trim()})`;
      }
    }
  } catch {
    // Ignore non-JSON error bodies.
  }
  return humanizeError(detail || fallback, resp.status).summary;
}

function mcpStateBadgeTone(state: string): BadgeTone {
  switch (state) {
    case McpCardState.On:
      return BadgeTone.Ready;
    case McpCardState.ServerDown:
      return BadgeTone.Blocked;
    case McpCardState.OnNoTools:
    case McpCardState.OffInSetup:
      return BadgeTone.NeedsYou;
    case McpCardState.InstalledOff:
    default:
      return BadgeTone.Off;
  }
}

function mcpStateLabel(state: string): string {
  switch (state) {
    case McpCardState.On:
      return "On";
    case McpCardState.OnNoTools:
      return "On (no tools)";
    case McpCardState.ServerDown:
      return "Down";
    case McpCardState.OffInSetup:
      return "Off in setup";
    case McpCardState.InstalledOff:
    default:
      return "Off";
  }
}

function connectionBadgeTone(state?: string): BadgeTone {
  if (state === "active" || state === ReviewedConnectionState.Ready) return BadgeTone.Ready;
  if (
    state === ReviewedConnectionState.Revoked
    || state === "disconnected"
    || state === "stopped"
  ) {
    return BadgeTone.Off;
  }
  return BadgeTone.NeedsYou;
}

function isFutureIso(value?: string): boolean {
  if (!value) return false;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) && parsed > Date.now();
}

export function ConnectorsTab({ bridge }: ConnectorsTabProps) {
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [reviewedConnectors, setReviewedConnectors] = useState<ReviewedConnectorItem[]>([]);
  const [reviewedError, setReviewedError] = useState<string | null>(null);

  const [mailConnections, setMailConnections] = useState<MailConnectionItem[]>([]);
  const [mailConsents, setMailConsents] = useState<MailReadConsentItem[]>([]);
  const [mailError, setMailError] = useState<string | null>(null);

  const [calendarConnections, setCalendarConnections] = useState<CalendarConnectionItem[]>([]);
  const [calendarError, setCalendarError] = useState<string | null>(null);

  const [githubStatus, setGithubStatus] = useState<GitHubActivityStatus | null>(null);
  const [githubError, setGithubError] = useState<string | null>(null);

  const [forgejoStatus, setForgejoStatus] = useState<ForgejoConnectionStatus | null>(null);
  const [forgejoError, setForgejoError] = useState<string | null>(null);

  const [telegramStatus, setTelegramStatus] = useState<TelegramStatusSummary | null>(null);
  const [telegramOutbox, setTelegramOutbox] = useState<TelegramOutboxSummary[]>([]);
  const [telegramError, setTelegramError] = useState<string | null>(null);
  const [telegramTokenInput, setTelegramTokenInput] = useState("");

  const [mcpCards, setMcpCards] = useState<McpConnectorCard[]>([]);
  const [mcpError, setMcpError] = useState<string | null>(null);
  const [mcpDraftTools, setMcpDraftTools] = useState<Record<string, Record<string, boolean>>>({});

  const [installName, setInstallName] = useState("");
  const [installUrl, setInstallUrl] = useState("");
  const [installDescription, setInstallDescription] = useState("");

  const loadSeqRef = useRef(0);

  const syncDraftTools = useCallback((cards: McpConnectorCard[], resetServer?: string) => {
    setMcpDraftTools((prev) => {
      const next: Record<string, Record<string, boolean>> = {};
      for (const card of cards) {
        const existing = resetServer === card.server ? undefined : prev[card.server];
        const map: Record<string, boolean> = {};
        for (const tool of card.tools) {
          map[tool.name] = existing && Object.prototype.hasOwnProperty.call(existing, tool.name)
            ? Boolean(existing[tool.name])
            : Boolean(tool.allowed);
        }
        next[card.server] = map;
      }
      return next;
    });
  }, []);

  const loadAll = useCallback(async (resetMcpServer?: string) => {
    const seq = ++loadSeqRef.current;
    const isCurrent = () => seq === loadSeqRef.current;
    setLoading(true);
    try {
      const paired = await isMobilePairingActive(bridge);
      if (!isCurrent() || paired) return;

      const results = await Promise.allSettled([
        bridge.apiFetch("/api/connectors", { cache: "no-store" }),
        bridge.apiFetch("/api/connectors/mcp", { cache: "no-store" }),
        bridge.apiFetch("/api/capabilities/mail/connections", { cache: "no-store" }),
        bridge.apiFetch("/api/capabilities/mail/read-consents", { cache: "no-store" }),
        bridge.apiFetch("/api/calendar/connections", { cache: "no-store" }),
        bridge.apiFetch("/api/capabilities/github/activity", { cache: "no-store" }),
        bridge.apiFetch("/api/capabilities/forgejo/connection", { cache: "no-store" }),
        bridge.apiFetch("/api/telegram/status", { cache: "no-store" }),
        bridge.apiFetch("/api/telegram/outbox", { cache: "no-store" }),
      ]);
      if (!isCurrent()) return;

      const [
        reviewedRes,
        mcpRes,
        mailConnRes,
        mailConsentRes,
        calRes,
        ghRes,
        forgejoRes,
        tgStatusRes,
        tgOutboxRes,
      ] = results;

      // Reviewed connectors
      if (reviewedRes.status === "fulfilled") {
        if (reviewedRes.value.ok) {
          const data = (await reviewedRes.value.json()) as { connectors?: ReviewedConnectorItem[] };
          if (isCurrent()) {
            setReviewedConnectors(Array.isArray(data.connectors) ? data.connectors : []);
            setReviewedError(null);
          }
        } else {
          const msg = await readApiError(reviewedRes.value, "Failed to load reviewed connectors");
          if (isCurrent()) setReviewedError(msg);
        }
      } else if (isCurrent()) {
        setReviewedError(humanizeError(String(reviewedRes.reason)).summary);
      }

      // MCP cards
      if (mcpRes.status === "fulfilled") {
        if (mcpRes.value.ok) {
          const data = (await mcpRes.value.json()) as { cards?: McpConnectorCard[] };
          const cards = Array.isArray(data.cards) ? data.cards : [];
          if (isCurrent()) {
            setMcpCards(cards);
            syncDraftTools(cards, resetMcpServer);
            setMcpError(null);
          }
        } else {
          const msg = await readApiError(mcpRes.value, "Failed to load MCP connector cards");
          if (isCurrent()) setMcpError(msg);
        }
      } else if (isCurrent()) {
        setMcpError(humanizeError(String(mcpRes.reason)).summary);
      }

      // Gmail
      let mailErr: string | null = null;
      if (mailConnRes.status === "fulfilled") {
        if (mailConnRes.value.ok) {
          const data = (await mailConnRes.value.json()) as { connections?: MailConnectionItem[] };
          if (isCurrent()) setMailConnections(Array.isArray(data.connections) ? data.connections : []);
        } else {
          mailErr = await readApiError(mailConnRes.value, "Failed to load Gmail connections");
        }
      } else {
        mailErr = humanizeError(String(mailConnRes.reason)).summary;
      }
      if (mailConsentRes.status === "fulfilled" && mailConsentRes.value.ok) {
        const data = (await mailConsentRes.value.json()) as { consents?: MailReadConsentItem[] };
        if (isCurrent()) setMailConsents(Array.isArray(data.consents) ? data.consents : []);
      } else {
        if (isCurrent()) setMailConsents([]);
        if (!mailErr && mailConsentRes.status === "fulfilled") {
          mailErr = await readApiError(mailConsentRes.value, "Failed to load Gmail read consents");
        } else if (!mailErr && mailConsentRes.status === "rejected") {
          mailErr = humanizeError(String(mailConsentRes.reason)).summary;
        }
      }
      if (isCurrent()) setMailError(mailErr);

      // Google Calendar
      if (calRes.status === "fulfilled") {
        if (calRes.value.ok) {
          const data = (await calRes.value.json()) as { connections?: CalendarConnectionItem[] };
          if (isCurrent()) {
            setCalendarConnections(Array.isArray(data.connections) ? data.connections : []);
            setCalendarError(null);
          }
        } else {
          const msg = await readApiError(calRes.value, "Failed to load Calendar connections");
          if (isCurrent()) setCalendarError(msg);
        }
      } else if (isCurrent()) {
        setCalendarError(humanizeError(String(calRes.reason)).summary);
      }

      // GitHub Activity
      if (ghRes.status === "fulfilled") {
        if (ghRes.value.ok) {
          const data = (await ghRes.value.json()) as GitHubActivityStatus;
          if (isCurrent()) {
            setGithubStatus(data);
            setGithubError(null);
          }
        } else {
          const msg = await readApiError(ghRes.value, "Failed to load GitHub Activity status");
          if (isCurrent()) setGithubError(msg);
        }
      } else if (isCurrent()) {
        setGithubError(humanizeError(String(ghRes.reason)).summary);
      }

      // Forgejo
      if (forgejoRes.status === "fulfilled") {
        if (forgejoRes.value.ok) {
          const data = (await forgejoRes.value.json()) as ForgejoConnectionStatus;
          if (isCurrent()) {
            setForgejoStatus(data);
            setForgejoError(null);
          }
        } else {
          const msg = await readApiError(forgejoRes.value, "Failed to load Forgejo connection status");
          if (isCurrent()) setForgejoError(msg);
        }
      } else if (isCurrent()) {
        setForgejoError(humanizeError(String(forgejoRes.reason)).summary);
      }

      // Telegram
      let tgErr: string | null = null;
      if (tgStatusRes.status === "fulfilled") {
        if (tgStatusRes.value.ok) {
          const data = (await tgStatusRes.value.json()) as TelegramStatusSummary;
          if (isCurrent()) setTelegramStatus(data);
        } else {
          tgErr = await readApiError(tgStatusRes.value, "Failed to load Telegram status");
        }
      } else {
        tgErr = humanizeError(String(tgStatusRes.reason)).summary;
      }
      if (tgOutboxRes.status === "fulfilled" && tgOutboxRes.value.ok) {
        const data = (await tgOutboxRes.value.json()) as { outbox?: TelegramOutboxSummary[] };
        if (isCurrent()) setTelegramOutbox(Array.isArray(data.outbox) ? data.outbox : []);
      } else {
        if (isCurrent()) setTelegramOutbox([]);
        if (!tgErr && tgOutboxRes.status === "fulfilled") {
          tgErr = await readApiError(tgOutboxRes.value, "Failed to load Telegram outbox");
        } else if (!tgErr && tgOutboxRes.status === "rejected") {
          tgErr = humanizeError(String(tgOutboxRes.reason)).summary;
        }
      }
      if (isCurrent()) setTelegramError(tgErr);
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [bridge, syncDraftTools]);

  useEffect(() => {
    void loadAll();
    return () => {
      loadSeqRef.current += 1;
    };
  }, [loadAll]);

  const runAction = useCallback(
    async (
      key: string,
      url: string,
      init: RequestInit,
      successText: string,
      errorFallback: string,
      onError: (msg: string | null) => void,
      resetMcpServer?: string,
    ) => {
      setBusyKey(key);
      setNotice(null);
      onError(null);
      try {
        const resp = await bridge.apiFetch(url, init);
        if (!resp.ok) {
          onError(await readApiError(resp, errorFallback));
          return;
        }
        setNotice(successText);
        await loadAll(resetMcpServer);
      } catch (err) {
        onError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
      } finally {
        setBusyKey(null);
      }
    },
    [bridge, loadAll],
  );

  const handleInstallMcp = async () => {
    const name = installName.trim();
    const url = installUrl.trim();
    if (!name || !url) {
      setMcpError("Enter both a server name and endpoint URL.");
      return;
    }
    setBusyKey("mcp:install");
    setMcpError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch("/api/connectors/mcp", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name,
          url,
          description: installDescription.trim(),
        }),
      });
      if (!resp.ok) {
        setMcpError(await readApiError(resp, "Failed to install MCP server card"));
        return;
      }
      setInstallName("");
      setInstallUrl("");
      setInstallDescription("");
      setNotice(`Installed MCP card "${name}" (turned off, zero tools allowed).`);
      await loadAll();
    } catch (err) {
      setMcpError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
    } finally {
      setBusyKey(null);
    }
  };

  const handleSaveMcpTools = async (card: McpConnectorCard) => {
    const selections = mcpDraftTools[card.server] ?? {};
    const allowed = Object.entries(selections)
      .filter(([, checked]) => checked)
      .map(([name]) => name);
    await runAction(
      `mcp:tools:${card.server}`,
      `/api/connectors/mcp/${encodeURIComponent(card.server)}/tools`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ allowed }),
      },
      `Saved ${allowed.length} allowed tool(s) for ${card.display_name}.`,
      "Failed to update allowed tools",
      setMcpError,
      card.server,
    );
  };

  return (
    <div className="px-sidebar-stack" data-testid="connectors-tab">
      <div className="px-row-between">
        <span className="px-label">Connections Hub</span>
        <PixelButton
          variant={ButtonVariant.Ghost}
          disabled={loading || busyKey !== null}
          onClick={() => void loadAll()}
        >
          <PixelIcon name={PixelIconName.Refresh} />
          <span>{loading ? "Refreshing…" : "Refresh Hub"}</span>
        </PixelButton>
      </div>

      {notice ? <div className="px-muted" data-testid="connectors-notice">{notice}</div> : null}

      {/* Personal Integrations */}
      <div className="px-label">Personal Integrations</div>
      <div className="px-editor-grid">
        {/* Gmail */}
        <PixelFrame className="px-editor-card" data-testid="connector-card-gmail">
          <div className="px-row-between">
            <strong>Gmail</strong>
            <PixelBadge tone={mailConnections.some((c) => c.state === "active") ? BadgeTone.Ready : BadgeTone.Off}>
              {mailConnections.some((c) => c.state === "active") ? "Active" : "Not Connected"}
            </PixelBadge>
          </div>
          {mailError ? <div className="px-muted">{mailError}</div> : null}
          {mailConnections.length === 0 ? (
            <div className="px-muted">No Gmail connections configured.</div>
          ) : (
            <ul className="px-list">
              {mailConnections.map((conn) => {
                const activeConsents = mailConsents.filter(
                  (c) =>
                    c.connection_id === conn.connection_id
                    && c.state === "active"
                    && c.source_read_allowed
                    && isFutureIso(c.expires_at),
                ).length;
                return (
                  <li key={conn.connection_id} className="px-list-item">
                    <div className="px-row-between">
                      <span>{conn.label || conn.connection_id}</span>
                      <PixelBadge tone={connectionBadgeTone(conn.state)}>{conn.state}</PixelBadge>
                    </div>
                    <div className="px-muted">
                      Scope: {conn.scope_status} · Active consents: {activeConsents}
                    </div>
                    <div className="px-row-gap">
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={busyKey !== null || conn.state === "revoked"}
                        onClick={() =>
                          void runAction(
                            `mail:verify:${conn.connection_id}`,
                            `/api/capabilities/mail/connections/${encodeURIComponent(conn.connection_id)}/verify`,
                            {
                              method: "POST",
                              headers: { "Content-Type": "application/json" },
                              body: JSON.stringify({
                                expected_revision: conn.revision,
                                request_uuid: makeIdempotencyKey("mail-verify"),
                              }),
                            },
                            `Verified Gmail connection "${conn.label || conn.connection_id}".`,
                            "Failed to verify Gmail connection",
                            setMailError,
                          )
                        }
                      >
                        <span>Verify</span>
                      </PixelButton>
                      <PixelButton
                        variant={ButtonVariant.Danger}
                        disabled={busyKey !== null || conn.state === "revoked"}
                        onClick={() =>
                          void runAction(
                            `mail:delete:${conn.connection_id}`,
                            `/api/capabilities/mail/connections/${encodeURIComponent(conn.connection_id)}`,
                            {
                              method: "DELETE",
                              headers: { "Content-Type": "application/json" },
                              body: JSON.stringify({
                                expected_revision: conn.revision,
                                idempotency_key: makeIdempotencyKey("mail-disconnect"),
                              }),
                            },
                            `Disconnected Gmail connection "${conn.label || conn.connection_id}".`,
                            "Failed to disconnect Gmail connection",
                            setMailError,
                          )
                        }
                      >
                        <span>Disconnect</span>
                      </PixelButton>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </PixelFrame>

        {/* Google Calendar */}
        <PixelFrame className="px-editor-card" data-testid="connector-card-calendar">
          <div className="px-row-between">
            <strong>Google Calendar</strong>
            <PixelBadge tone={calendarConnections.some((c) => c.state === "active") ? BadgeTone.Ready : BadgeTone.Off}>
              {calendarConnections.some((c) => c.state === "active") ? "Active" : "Not Connected"}
            </PixelBadge>
          </div>
          {calendarError ? <div className="px-muted">{calendarError}</div> : null}
          {calendarConnections.length === 0 ? (
            <div className="px-muted">No Calendar connections configured.</div>
          ) : (
            <ul className="px-list">
              {calendarConnections.map((conn) => (
                <li key={conn.connection_id} className="px-list-item">
                  <div className="px-row-between">
                    <span>{conn.label || conn.connection_id}</span>
                    <PixelBadge tone={connectionBadgeTone(conn.state)}>{conn.state}</PixelBadge>
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null || conn.state === "revoked"}
                      onClick={() =>
                        void runAction(
                          `cal:verify:${conn.connection_id}`,
                          `/api/calendar/connections/${encodeURIComponent(conn.connection_id)}/verify`,
                          {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_revision: conn.revision,
                              idempotency_key: makeIdempotencyKey("cal-verify"),
                            }),
                          },
                          `Verified Calendar connection "${conn.label || conn.connection_id}".`,
                          "Failed to verify Calendar connection",
                          setCalendarError,
                        )
                      }
                    >
                      <span>Verify</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Danger}
                      disabled={busyKey !== null || conn.state === "revoked"}
                      onClick={() =>
                        void runAction(
                          `cal:delete:${conn.connection_id}`,
                          `/api/calendar/connections/${encodeURIComponent(conn.connection_id)}`,
                          {
                            method: "DELETE",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_revision: conn.revision,
                              idempotency_key: makeIdempotencyKey("cal-disconnect"),
                            }),
                          },
                          `Disconnected Calendar connection "${conn.label || conn.connection_id}".`,
                          "Failed to disconnect Calendar connection",
                          setCalendarError,
                        )
                      }
                    >
                      <span>Disconnect</span>
                    </PixelButton>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </PixelFrame>

        {/* GitHub Activity */}
        <PixelFrame className="px-editor-card" data-testid="connector-card-github">
          <div className="px-row-between">
            <strong>GitHub Activity</strong>
            <PixelBadge tone={connectionBadgeTone(githubStatus?.source?.state)}>
              {githubStatus?.source?.state ?? "Off"}
            </PixelBadge>
          </div>
          {githubError ? <div className="px-muted">{githubError}</div> : null}
          {githubStatus ? (
            <>
              <div className="px-muted">
                {githubStatus.source?.identity_login
                  ? `Login: ${githubStatus.source.identity_login}`
                  : githubStatus.message || "Local gh CLI activity source is not active."}
              </div>
              <div className="px-row-gap">
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  disabled={busyKey !== null}
                  onClick={() =>
                    void runAction(
                      "gh:check",
                      "/api/capabilities/github/activity/gh/check",
                      {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ acknowledge_gh_login_check: true }),
                      },
                      "Checked local gh login.",
                      "Failed to check local gh login",
                      setGithubError,
                    )
                  }
                >
                  <span>Check gh login</span>
                </PixelButton>
                {typeof githubStatus.source?.revision === "number" && githubStatus.source?.state === "active" ? (
                  <PixelButton
                    variant={ButtonVariant.Danger}
                    disabled={busyKey !== null}
                    onClick={() =>
                      void runAction(
                        "gh:revoke",
                        "/api/capabilities/github/activity/revoke",
                        {
                          method: "POST",
                          headers: { "Content-Type": "application/json" },
                          body: JSON.stringify({ expected_revision: githubStatus.source!.revision }),
                        },
                        "Revoked GitHub Activity access.",
                        "Failed to revoke GitHub Activity",
                        setGithubError,
                      )
                    }
                  >
                    <span>Revoke</span>
                  </PixelButton>
                ) : null}
              </div>
            </>
          ) : !githubError ? (
            <div className="px-muted">Loading GitHub Activity…</div>
          ) : null}
        </PixelFrame>

        {/* Forgejo */}
        <PixelFrame className="px-editor-card" data-testid="connector-card-forgejo">
          <div className="px-row-between">
            <strong>Forgejo</strong>
            <PixelBadge tone={forgejoStatus?.configured ? connectionBadgeTone(forgejoStatus.state) : BadgeTone.Off}>
              {forgejoStatus?.configured ? forgejoStatus.state : "Not Configured"}
            </PixelBadge>
          </div>
          {forgejoError ? <div className="px-muted">{forgejoError}</div> : null}
          {forgejoStatus ? (
            <>
              <div className="px-muted">
                {forgejoStatus.configured
                  ? `Login: ${forgejoStatus.provider_login || "unverified"} · Read consent: ${forgejoStatus.read_consent_active ? "active" : "off"}`
                  : "No Forgejo connection configured."}
              </div>
              {forgejoStatus.configured && forgejoStatus.revision >= 1 && forgejoStatus.state !== "revoked" ? (
                <div className="px-row-gap">
                  <PixelButton
                    variant={ButtonVariant.Danger}
                    disabled={busyKey !== null}
                    onClick={() =>
                      void runAction(
                        "forgejo:revoke",
                        "/api/capabilities/forgejo/connection/revoke",
                        {
                          method: "POST",
                          headers: { "Content-Type": "application/json" },
                          body: JSON.stringify({ expected_revision: forgejoStatus.revision }),
                        },
                        "Revoked Forgejo connection.",
                        "Failed to revoke Forgejo connection",
                        setForgejoError,
                      )
                    }
                  >
                    <span>Revoke</span>
                  </PixelButton>
                </div>
              ) : null}
            </>
          ) : !forgejoError ? (
            <div className="px-muted">Loading Forgejo…</div>
          ) : null}
        </PixelFrame>

        {/* Telegram */}
        <PixelFrame className="px-editor-card" data-testid="connector-card-telegram">
          <div className="px-row-between">
            <strong>Telegram</strong>
            <PixelBadge tone={telegramStatus?.configured ? BadgeTone.Ready : telegramStatus?.pairing_state === "awaiting_start" ? BadgeTone.NeedsYou : BadgeTone.Off}>
              {telegramStatus?.configured ? "Connected" : telegramStatus?.pairing_state === "awaiting_start" ? "Waiting for /start" : "Not Connected"}
            </PixelBadge>
          </div>
          {telegramError ? <div className="px-muted">{telegramError}</div> : null}
          {telegramStatus ? (
            <>
              <div className="px-muted">
                {telegramStatus.bot_username ? `@${telegramStatus.bot_username} · ` : ""}
                Mode: {telegramStatus.transport_mode ?? "unavailable"} · Outbox items: {telegramOutbox.length}
              </div>
              {!telegramStatus.configured && telegramStatus.pairing_state !== "awaiting_start" ? (
                <div className="px-sidebar-stack" data-testid="telegram-step-1">
                  <label className="px-form-row">
                    <span className="px-muted">1. Paste @BotFather token</span>
                    <input
                      className="px-input"
                      type="password"
                      aria-label="Telegram Bot Token"
                      placeholder="123456:ABC-DEF..."
                      value={telegramTokenInput}
                      onChange={(e) => setTelegramTokenInput(e.target.value)}
                    />
                  </label>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={busyKey !== null || !telegramTokenInput.trim()}
                      onClick={() => {
                        const token = telegramTokenInput.trim();
                        setTelegramTokenInput("");
                        void runAction(
                          "telegram:token",
                          "/api/telegram/bot-token",
                          {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ bot_token: token }),
                          },
                          "Bot verified. Open Telegram and tap Start to finish pairing.",
                          "Failed to verify Telegram bot token",
                          setTelegramError,
                        );
                      }}
                    >
                      <span>Connect Bot</span>
                    </PixelButton>
                  </div>
                </div>
              ) : null}
              {telegramStatus.pairing_state === "awaiting_start"
                && typeof telegramStatus.deep_link === "string"
                && telegramStatus.deep_link.startsWith("https://t.me/") ? (
                <div className="px-sidebar-stack" data-testid="telegram-step-2">
                  <div className="px-muted">
                    2. Open your bot in Telegram and send Start to pair automatically. Pairing grants 1-year unattended delivery consent; you can revoke anytime.
                  </div>
                  <div className="px-row-gap">
                    <a
                      href={telegramStatus.deep_link}
                      target="_blank"
                      rel="noreferrer"
                      className="px-link"
                    >
                      Open @{telegramStatus.bot_username || "bot"} in Telegram
                    </a>
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null}
                      onClick={() =>
                        void runAction(
                          "telegram:poll-pair",
                          "/api/telegram/poll-live",
                          { method: "POST" },
                          "Checked Telegram for pairing update.",
                          "Failed to check Telegram updates",
                          setTelegramError,
                        )
                      }
                    >
                      <span>Check Connection</span>
                    </PixelButton>
                  </div>
                </div>
              ) : null}
              {telegramStatus.pairing_state !== "active" && telegramStatus.briefing_route_enabled ? (
                <label className="px-row-gap">
                  <input
                    type="checkbox"
                    checked
                    disabled={busyKey !== null}
                    onChange={() =>
                      void runAction(
                        "telegram:briefing-route",
                        "/api/telegram/briefing-route",
                        {
                          method: "POST",
                          headers: { "Content-Type": "application/json" },
                          body: JSON.stringify({ enabled: false }),
                        },
                        "Daily briefings reverted to desktop/web.",
                        "Failed to update briefing delivery route",
                        setTelegramError,
                      )
                    }
                  />
                  <span>Deliver daily briefings to Telegram (uncheck to revert)</span>
                </label>
              ) : null}
              {telegramStatus.pairing_state === "active" ? (
                <div className="px-sidebar-stack">
                  <label className="px-row-gap">
                    <input
                      type="checkbox"
                      checked={Boolean(telegramStatus.briefing_route_enabled)}
                      disabled={busyKey !== null}
                      onChange={(e) =>
                        void runAction(
                          "telegram:briefing-route",
                          "/api/telegram/briefing-route",
                          {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ enabled: e.target.checked }),
                          },
                          e.target.checked
                            ? "Daily briefings will deliver to Telegram first."
                            : "Daily briefings reverted to desktop/web.",
                          "Failed to update briefing delivery route",
                          setTelegramError,
                        )
                      }
                    />
                    <span>Deliver daily briefings to Telegram</span>
                  </label>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null}
                      onClick={() =>
                        void runAction(
                          "telegram:test-send",
                          "/api/telegram/test-send",
                          { method: "POST" },
                          "Sent test message to Telegram.",
                          "Failed to send Telegram test message",
                          setTelegramError,
                        )
                      }
                    >
                      <span>Send Test Message</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null}
                      onClick={() =>
                        void runAction(
                          "telegram:poll-live",
                          "/api/telegram/poll-live",
                          { method: "POST" },
                          "Checked Telegram updates.",
                          "Failed to check Telegram updates",
                          setTelegramError,
                        )
                      }
                    >
                      <span>Check Updates</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Danger}
                      disabled={busyKey !== null}
                      onClick={() =>
                        void runAction(
                          "telegram:revoke",
                          "/api/telegram/revoke",
                          { method: "POST" },
                          "Revoked Telegram pairing.",
                          "Failed to revoke Telegram pairing",
                          setTelegramError,
                        )
                      }
                    >
                      <span>Revoke</span>
                    </PixelButton>
                  </div>
                </div>
              ) : null}
            </>
          ) : !telegramError ? (
            <div className="px-muted">Loading Telegram…</div>
          ) : null}
        </PixelFrame>
      </div>

      {/* Reviewed Connectors */}
      <div className="px-label">Reviewed Connectors ({reviewedConnectors.length})</div>
      {reviewedError ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted">{reviewedError}</div>
        </PixelFrame>
      ) : null}
      {reviewedConnectors.length === 0 ? (
        <div className="px-muted">No reviewed connectors reported.</div>
      ) : (
        <ul className="px-list" data-testid="reviewed-connectors-list">
          {reviewedConnectors.map((connector) => (
            <li key={connector.connector_id} className="px-list-item">
              <div className="px-row-between">
                <strong>{connector.display_name || connector.connector_id}</strong>
                <PixelBadge tone={connector.enabled ? BadgeTone.Ready : BadgeTone.Off}>
                  {connector.enabled ? "Enabled" : "Disabled"}
                </PixelBadge>
              </div>
              {connector.unavailable_reason ? (
                <div className="px-muted">Unavailable: {connector.unavailable_reason}</div>
              ) : null}
              {connector.connections.length === 0 ? (
                <div className="px-muted">No active connections.</div>
              ) : (
                connector.connections.map((conn) => (
                  <div key={conn.connection_id} className="px-sidebar-stack">
                    <div className="px-row-between">
                      <span>{conn.account_label || conn.connection_id}</span>
                      <div className="px-row-gap">
                        <PixelBadge tone={connectionBadgeTone(conn.state)}>{conn.state}</PixelBadge>
                        <PixelButton
                          variant={ButtonVariant.Danger}
                          disabled={
                            busyKey !== null
                            || conn.state === ReviewedConnectionState.Revoked
                            || conn.state === ReviewedConnectionState.Revoking
                            || conn.state === "disconnected"
                          }
                          onClick={() =>
                            void runAction(
                              `conn:disc:${conn.connection_id}`,
                              `/api/connectors/connections/${encodeURIComponent(conn.connection_id)}/disconnect`,
                              {
                                method: "POST",
                                headers: { "Content-Type": "application/json" },
                                body: JSON.stringify({ expected_revision: conn.revision }),
                              },
                              `Disconnected ${connector.display_name}.`,
                              "Failed to disconnect connector",
                              setReviewedError,
                            )
                          }
                        >
                          <span>Disconnect</span>
                        </PixelButton>
                      </div>
                    </div>
                    {(conn.grants ?? []).map((grant) => (
                      <div key={grant.grant_id} className="px-row-between">
                        <span className="px-muted">
                          Grant: {grant.capability_id ?? grant.grant_id} ({grant.state})
                        </span>
                        <PixelButton
                          variant={ButtonVariant.Danger}
                          disabled={busyKey !== null || grant.state === "revoked"}
                          onClick={() =>
                            void runAction(
                              `grant:rev:${grant.grant_id}`,
                              `/api/connectors/grants/${encodeURIComponent(grant.grant_id)}/revoke`,
                              {
                                method: "POST",
                                headers: { "Content-Type": "application/json" },
                                body: JSON.stringify({ expected_revision: grant.revision }),
                              },
                              `Revoked grant ${grant.capability_id ?? grant.grant_id}.`,
                              "Failed to revoke connector grant",
                              setReviewedError,
                            )
                          }
                        >
                          <span>Revoke Grant</span>
                        </PixelButton>
                      </div>
                    ))}
                  </div>
                ))
              )}
            </li>
          ))}
        </ul>
      )}

      {/* MCP Server Connector Cards */}
      <div className="px-label">MCP Server Connector Cards ({mcpCards.length})</div>
      {mcpError ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted">{mcpError}</div>
        </PixelFrame>
      ) : null}

      <PixelFrame className="px-editor-card" data-testid="mcp-install-form">
        <div className="px-label">Add MCP Server Card (starts off, 0 tools allowed)</div>
        <div className="px-editor-grid">
          <label className="px-form-row">
            <span className="px-muted">Name</span>
            <input
              className="px-input"
              aria-label="MCP Server Name"
              placeholder="my-server"
              value={installName}
              onChange={(e) => setInstallName(e.target.value)}
            />
          </label>
          <label className="px-form-row">
            <span className="px-muted">Endpoint URL</span>
            <input
              className="px-input"
              aria-label="MCP Server URL"
              placeholder="http://127.0.0.1:8080/mcp"
              value={installUrl}
              onChange={(e) => setInstallUrl(e.target.value)}
            />
          </label>
          <label className="px-form-row">
            <span className="px-muted">Description</span>
            <input
              className="px-input"
              aria-label="MCP Server Description"
              placeholder="Optional description"
              value={installDescription}
              onChange={(e) => setInstallDescription(e.target.value)}
            />
          </label>
        </div>
        <div className="px-row-gap">
          <PixelButton
            variant={ButtonVariant.Primary}
            disabled={busyKey !== null}
            onClick={() => void handleInstallMcp()}
          >
            <span>Install Card</span>
          </PixelButton>
        </div>
      </PixelFrame>

      {mcpCards.length === 0 ? (
        <div className="px-muted">No MCP server cards installed.</div>
      ) : (
        <ul className="px-list" data-testid="mcp-cards-list">
          {mcpCards.map((card) => {
            const readOnly = Boolean(card.packaged);
            const draft = mcpDraftTools[card.server] ?? {};
            return (
              <li key={card.server} className="px-list-item" data-testid={`mcp-card-${card.server}`}>
                <div className="px-row-between">
                  <strong>{card.display_name || card.server}</strong>
                  <div className="px-row-gap">
                    {readOnly ? <PixelBadge tone={BadgeTone.Off}>Packaged</PixelBadge> : null}
                    <PixelBadge tone={mcpStateBadgeTone(card.state)}>{mcpStateLabel(card.state)}</PixelBadge>
                  </div>
                </div>
                <div className="px-muted">
                  Server: {card.server} · Allowed tools: {card.allowed_count} · Discovered: {card.tools.length}
                </div>
                <div className="px-row-gap">
                  {!card.enabled ? (
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={readOnly || busyKey !== null}
                      onClick={() =>
                        void runAction(
                          `mcp:on:${card.server}`,
                          `/api/connectors/mcp/${encodeURIComponent(card.server)}/turn-on`,
                          { method: "POST" },
                          `Turned on MCP card "${card.display_name}".`,
                          "Failed to turn on MCP server",
                          setMcpError,
                        )
                      }
                    >
                      <span>Turn On</span>
                    </PixelButton>
                  ) : null}
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    disabled={readOnly || busyKey !== null}
                    onClick={() =>
                      void runAction(
                        `mcp:check:${card.server}`,
                        `/api/connectors/mcp/${encodeURIComponent(card.server)}/check-again`,
                        { method: "POST" },
                        `Checked MCP card "${card.display_name}".`,
                        "Failed to reconnect MCP server",
                        setMcpError,
                      )
                    }
                  >
                    <span>Check Again</span>
                  </PixelButton>
                </div>
                {card.tools.length > 0 ? (
                  <div className="px-sidebar-stack">
                    {card.tools.map((tool) => (
                      <label key={tool.name} className="px-row-gap">
                        <input
                          type="checkbox"
                          disabled={readOnly}
                          checked={Boolean(draft[tool.name])}
                          onChange={(e) =>
                            setMcpDraftTools((prev) => ({
                              ...prev,
                              [card.server]: {
                                ...(prev[card.server] ?? {}),
                                [tool.name]: e.target.checked,
                              },
                            }))
                          }
                        />
                        <span>{tool.name}</span>
                        <span className="px-muted">({tool.kind})</span>
                      </label>
                    ))}
                    <div className="px-row-gap">
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={readOnly || busyKey !== null}
                        onClick={() => void handleSaveMcpTools(card)}
                      >
                        <span>Save Allowed Tools</span>
                      </PixelButton>
                    </div>
                  </div>
                ) : null}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

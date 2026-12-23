import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  HostPlatform,
  McpCardState,
  PixelIconName,
  ReviewedConnectionState,
  SettingsSection,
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
  focusTarget?: string | null;
  onOpenAccountRecovery?: () => void;
}

function normalizeFocusCardKey(target?: string | null): string | null {
  const raw = (target ?? "").trim().toLowerCase();
  if (!raw) return null;
  const cleaned = raw.startsWith("connector:") ? raw.slice("connector:".length) : raw;
  if (cleaned === "gmail" || cleaned === "mail") return "gmail";
  if (cleaned === "google_calendar" || cleaned === "calendar") return "calendar";
  if (cleaned === "github") return "github";
  if (cleaned === "forgejo") return "forgejo";
  if (cleaned === "telegram") return "telegram";
  return null;
}

function isWebCockpitOrigin(): boolean {
  if (typeof window === "undefined" || !window.location) return false;
  const proto = window.location.protocol;
  const port = window.location.port;
  const host = window.location.hostname;
  if (proto === "tauri:" || port === "1420" || host === "tauri.localhost") return false;
  return proto === "http:" || proto === "https:";
}

function oauthCallbackUrl(): string | null {
  if (!isWebCockpitOrigin()) return null;
  return `${window.location.origin}/connectors/callback`;
}

function pkceAuthMethod(connector?: ReviewedConnectorItem): string | null {
  if (!connector || !connector.enabled || !connector.available || !connector.runtime) return null;
  const method = connector.auth_methods?.find((m) => m.kind === "oauth2_pkce");
  return method?.id ?? null;
}

function parseSafeAuthorizeUrl(raw: unknown): string | null {
  if (typeof raw !== "string" || !raw.trim()) return null;
  try {
    const parsed = new URL(raw);
    if (parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    if (!parsed.hostname) return null;
    return parsed.toString();
  } catch {
    return null;
  }
}

function reviewedConnectorBadge(connector: ReviewedConnectorItem): { tone: BadgeTone; label: string } {
  if (!connector.enabled) return { tone: BadgeTone.Off, label: "Disabled" };
  const conns = connector.connections;
  if (conns.length === 0) return { tone: BadgeTone.Off, label: "Not connected" };
  if (conns.some((c) => c.state === ReviewedConnectionState.NeedsReconnect || c.state === ReviewedConnectionState.Revoking)) {
    return { tone: BadgeTone.NeedsYou, label: "Reconnect needed" };
  }
  if (conns.some((c) => c.state === "active" || c.state === ReviewedConnectionState.Ready)) {
    return { tone: BadgeTone.Ready, label: "Connected" };
  }
  if (conns.every((c) => c.state === ReviewedConnectionState.Revoked)) {
    return { tone: BadgeTone.Off, label: "Revoked" };
  }
  if (conns.some((c) => c.state === ReviewedConnectionState.Preparing)) {
    return { tone: BadgeTone.NeedsYou, label: "Preparing" };
  }
  return { tone: BadgeTone.Off, label: "Not connected" };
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

function extractSeraphHostLabel(origin?: string | null): string | null {
  const raw = (origin ?? "").trim();
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    const host = parsed.hostname.trim();
    if (!host || host === "tauri.localhost") return null;
    return host;
  } catch {
    return null;
  }
}

export function parseSafeHttpsOrigin(origin?: string | null): string | null {
  const raw = (origin ?? "").trim();
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    if (parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    if (!parsed.hostname || parsed.hostname === "tauri.localhost") return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

function isFutureIso(value?: string): boolean {
  if (!value) return false;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) && parsed > Date.now();
}

export function ConnectorsTab({ bridge, focusTarget, onOpenAccountRecovery }: ConnectorsTabProps) {
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [forgejoVaultKey, setForgejoVaultKey] = useState("");
  const focusedCardKey = normalizeFocusCardKey(focusTarget);
  const tabRootRef = useRef<HTMLDivElement | null>(null);

  const [reviewedConnectors, setReviewedConnectors] = useState<ReviewedConnectorItem[]>([]);
  const [reviewedError, setReviewedError] = useState<string | null>(null);

  const [mailConnections, setMailConnections] = useState<MailConnectionItem[]>([]);
  const [mailConsents, setMailConsents] = useState<MailReadConsentItem[]>([]);
  const [mailError, setMailError] = useState<string | null>(null);

  const [calendarConnections, setCalendarConnections] = useState<CalendarConnectionItem[]>([]);
  const [calendarError, setCalendarError] = useState<string | null>(null);

  const [githubStatus, setGithubStatus] = useState<GitHubActivityStatus | null>(null);
  const [githubError, setGithubError] = useState<string | null>(null);
  const [seraphHostLabel, setSeraphHostLabel] = useState<string | null>(null);
  const [httpsBackendOrigin, setHttpsBackendOrigin] = useState<string | null>(null);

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
  const [grantFormConnId, setGrantFormConnId] = useState<string | null>(null);
  const [grantCapabilityId, setGrantCapabilityId] = useState("");
  const [grantHowFarBackDays, setGrantHowFarBackDays] = useState<number>(7);
  const [grantSelectorInputs, setGrantSelectorInputs] = useState<Record<string, string>>({});
  const [grantModelEgress, setGrantModelEgress] = useState(false);

  const loadSeqRef = useRef(0);

  useEffect(() => {
    if (!focusedCardKey || !tabRootRef.current) return;
    const el = tabRootRef.current.querySelector(`[data-testid="connector-card-${focusedCardKey}"]`);
    if (el && typeof (el as HTMLElement).scrollIntoView === "function") {
      (el as HTMLElement).scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [focusedCardKey]);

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
      if (bridge.getEdgeStatus) {
        try {
          const edge = await bridge.getEdgeStatus();
          if (isCurrent()) {
            setSeraphHostLabel(extractSeraphHostLabel(edge?.backendOrigin));
            setHttpsBackendOrigin(parseSafeHttpsOrigin(edge?.backendOrigin));
          }
        } catch {
          if (isCurrent()) {
            setSeraphHostLabel(null);
            setHttpsBackendOrigin(null);
          }
        }
      }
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
    ): Promise<boolean> => {
      setBusyKey(key);
      setNotice(null);
      onError(null);
      try {
        const resp = await bridge.apiFetch(url, init);
        if (!resp.ok) {
          onError(await readApiError(resp, errorFallback));
          return false;
        }
        setNotice(successText);
        await loadAll(resetMcpServer);
        return true;
      } catch (err) {
        onError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
        return false;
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

  const handleConnectReviewed = async (
    connector: ReviewedConnectorItem,
    setSectionError: (msg: string | null) => void,
  ) => {
    const authMethod = pkceAuthMethod(connector);
    if (!authMethod) {
      setSectionError(`Interactive browser sign-in is not available for ${connector.display_name || connector.connector_id} on this host.`);
      return;
    }
    const key = `conn:connect:${connector.connector_id}`;
    setBusyKey(key);
    setNotice(null);
    setSectionError(null);
    try {
      const resp = await bridge.apiFetch(
        `/api/connectors/${encodeURIComponent(connector.connector_id)}/connect`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ auth_method: authMethod }),
        },
      );
      if (!resp.ok) {
        setSectionError(await readApiError(resp, `Failed to start ${connector.display_name || connector.connector_id} sign-in`));
        return;
      }
      const data = (await resp.json()) as { authorize_url?: unknown };
      const safeUrl = parseSafeAuthorizeUrl(data.authorize_url);
      if (!safeUrl) {
        setSectionError(`Invalid or unsupported sign-in URL returned for ${connector.display_name || connector.connector_id}.`);
        return;
      }
      if (typeof window !== "undefined" && typeof window.open === "function") {
        const opened = window.open(safeUrl, "_blank", "noopener,noreferrer");
        setNotice(
          opened
            ? `Opened ${connector.display_name || connector.connector_id} sign-in in your browser.`
            : "Popup blocked by browser. Allow popups for this site and try again.",
        );
      } else {
        setNotice(`Sign-in started for ${connector.display_name || connector.connector_id}.`);
      }
      await loadAll();
    } catch (err) {
      setSectionError(humanizeError(String(err)).summary);
    } finally {
      setBusyKey(null);
    }
  };

  const handleCopyCallbackUrl = async () => {
    const url = oauthCallbackUrl();
    if (!url) {
      setNotice("Open the web cockpit to complete OAuth sign-in callbacks.");
      return;
    }
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(url);
        setNotice(`Copied callback URL: ${url}`);
      } else {
        setNotice(`Callback URL: ${url}`);
      }
    } catch {
      setNotice(`Callback URL: ${url}`);
    }
  };

  const handleOpenDesktopOAuth = (
    serviceLabel: string,
    setSectionError: (msg: string | null) => void,
  ) => {
    setNotice(null);
    setSectionError(null);
    const safeOrigin = parseSafeHttpsOrigin(httpsBackendOrigin);
    if (!safeOrigin) {
      setSectionError(
        `Connect to your Seraph host over HTTPS first to sign in to ${serviceLabel} in your browser.`,
      );
      return;
    }
    const targetUrl = `${safeOrigin}/?settings=connectors`;
    if (typeof window !== "undefined" && typeof window.open === "function") {
      const opened = window.open(targetUrl, "_blank", "noopener,noreferrer");
      setNotice(
        opened
          ? `Opened ${serviceLabel} sign-in in your browser. Click Check Status after completing sign-in.`
          : "Browser window could not be opened. Allow popups or open your Seraph HTTPS URL directly.",
      );
    } else {
      setNotice(`Open ${targetUrl} in your browser to finish ${serviceLabel} sign-in.`);
    }
  };

  const isDesktopHost = bridge.platform !== HostPlatform.Web;

  const findReviewed = (...ids: string[]): ReviewedConnectorItem | undefined =>
    reviewedConnectors.find((c) => ids.includes(c.connector_id.toLowerCase()));

  const gmailReviewed = findReviewed("gmail", "mail");
  const calendarReviewed = findReviewed("google_calendar", "calendar");

  return (
    <div ref={tabRootRef} className="px-sidebar-stack" data-testid="connectors-tab">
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
        <PixelFrame
          className={`px-editor-card${focusedCardKey === "gmail" ? " px-editor-card--focused" : ""}`}
          data-testid="connector-card-gmail"
          data-focused={focusedCardKey === "gmail" ? "true" : undefined}
        >
          <div className="px-row-between">
            <strong>Gmail</strong>
            <PixelBadge tone={mailConnections.some((c) => c.state === "active") ? BadgeTone.Ready : BadgeTone.Off}>
              {mailConnections.some((c) => c.state === "active") ? "Active" : "Not Connected"}
            </PixelBadge>
          </div>
          {mailError ? <div className="px-muted">{mailError}</div> : null}
          {mailConnections.length === 0 ? (
            <div className="px-sidebar-stack">
              <div className="px-muted">No Gmail connections configured.</div>
              {isDesktopHost ? (
                <>
                  <div className="px-muted">
                    {httpsBackendOrigin
                      ? "Sign in with Google in your browser, then return here and click Check Status."
                      : "Pair with an HTTPS Seraph host to open Google sign-in in your browser."}
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={busyKey !== null || !httpsBackendOrigin}
                      onClick={() => handleOpenDesktopOAuth("Gmail", setMailError)}
                      data-testid="gmail-desktop-oauth-btn"
                    >
                      <span>Open in Browser to Sign In</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={loading || busyKey !== null}
                      onClick={() => void loadAll()}
                      data-testid="gmail-check-status-btn"
                    >
                      <span>Check Status</span>
                    </PixelButton>
                  </div>
                </>
              ) : (
                <>
                  <div className="px-muted">
                    {oauthCallbackUrl()
                      ? `Callback URL: ${oauthCallbackUrl()}`
                      : "Open the web cockpit to complete Google OAuth sign-in."}
                  </div>
                  <div className="px-row-gap">
                    {pkceAuthMethod(gmailReviewed) && isWebCockpitOrigin() ? (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={busyKey !== null}
                        onClick={() => gmailReviewed && void handleConnectReviewed(gmailReviewed, setMailError)}
                      >
                        <span>Connect Gmail</span>
                      </PixelButton>
                    ) : null}
                    {oauthCallbackUrl() ? (
                      <PixelButton
                        variant={ButtonVariant.Ghost}
                        disabled={busyKey !== null}
                        onClick={() => void handleCopyCallbackUrl()}
                      >
                        <span>Copy Callback URL</span>
                      </PixelButton>
                    ) : null}
                  </div>
                </>
              )}
            </div>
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
        <PixelFrame
          className={`px-editor-card${focusedCardKey === "calendar" ? " px-editor-card--focused" : ""}`}
          data-testid="connector-card-calendar"
          data-focused={focusedCardKey === "calendar" ? "true" : undefined}
        >
          <div className="px-row-between">
            <strong>Google Calendar</strong>
            <PixelBadge tone={calendarConnections.some((c) => c.state === "active") ? BadgeTone.Ready : BadgeTone.Off}>
              {calendarConnections.some((c) => c.state === "active") ? "Active" : "Not Connected"}
            </PixelBadge>
          </div>
          {calendarError ? <div className="px-muted">{calendarError}</div> : null}
          {calendarConnections.length === 0 ? (
            <div className="px-sidebar-stack">
              <div className="px-muted">No Calendar connections configured.</div>
              {isDesktopHost ? (
                <>
                  <div className="px-muted">
                    {httpsBackendOrigin
                      ? "Sign in with Google in your browser, then return here and click Check Status."
                      : "Pair with an HTTPS Seraph host to open Google sign-in in your browser."}
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={busyKey !== null || !httpsBackendOrigin}
                      onClick={() => handleOpenDesktopOAuth("Google Calendar", setCalendarError)}
                      data-testid="calendar-desktop-oauth-btn"
                    >
                      <span>Open in Browser to Sign In</span>
                    </PixelButton>
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={loading || busyKey !== null}
                      onClick={() => void loadAll()}
                      data-testid="calendar-check-status-btn"
                    >
                      <span>Check Status</span>
                    </PixelButton>
                  </div>
                </>
              ) : (
                <>
                  <div className="px-muted">
                    {oauthCallbackUrl()
                      ? `Callback URL: ${oauthCallbackUrl()}`
                      : "Open the web cockpit to complete Google OAuth sign-in."}
                  </div>
                  <div className="px-row-gap">
                    {pkceAuthMethod(calendarReviewed) && isWebCockpitOrigin() ? (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={busyKey !== null}
                        onClick={() => calendarReviewed && void handleConnectReviewed(calendarReviewed, setCalendarError)}
                      >
                        <span>Connect Google Calendar</span>
                      </PixelButton>
                    ) : null}
                    {oauthCallbackUrl() ? (
                      <PixelButton
                        variant={ButtonVariant.Ghost}
                        disabled={busyKey !== null}
                        onClick={() => void handleCopyCallbackUrl()}
                      >
                        <span>Copy Callback URL</span>
                      </PixelButton>
                    ) : null}
                  </div>
                </>
              )}
            </div>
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
        <PixelFrame
          className={`px-editor-card${focusedCardKey === "github" ? " px-editor-card--focused" : ""}`}
          data-testid="connector-card-github"
          data-focused={focusedCardKey === "github" ? "true" : undefined}
        >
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
                  : githubStatus.ownership_required || /no ownership identity/i.test(githubStatus.message ?? "")
                    ? "This sign-in is not yet linked to your operator ownership identity."
                    : githubStatus.message
                      || (seraphHostLabel
                        ? `Run 'gh auth login' on your Seraph host (${seraphHostLabel}), then click Check gh login.`
                        : "Run 'gh auth login' on your Seraph host (your Seraph server), then click Check gh login.")}
              </div>
              {githubStatus.ownership_required || /no ownership identity/i.test(githubStatus.message ?? "") ? (
                <div className="px-sidebar-stack" role="note" data-testid="github-ownership-guidance">
                  <div className="px-muted">
                    Set up account ownership to link this sign-in and unlock GitHub Activity.
                  </div>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={busyKey !== null}
                      data-testid="github-setup-ownership-btn"
                      onClick={() => {
                        if (onOpenAccountRecovery) {
                          onOpenAccountRecovery();
                        } else {
                          bridge.openSettings?.(SettingsSection.Security, "account-recovery");
                        }
                      }}
                    >
                      <span>Set up Account Ownership</span>
                    </PixelButton>
                  </div>
                </div>
              ) : null}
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
                      seraphHostLabel
                        ? `Checked gh login on Seraph host (${seraphHostLabel}).`
                        : "Checked gh login on your Seraph host.",
                      seraphHostLabel
                        ? `Failed to check gh login on Seraph host (${seraphHostLabel})`
                        : "Failed to check gh login on your Seraph host",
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
        <PixelFrame
          className={`px-editor-card${focusedCardKey === "forgejo" ? " px-editor-card--focused" : ""}`}
          data-testid="connector-card-forgejo"
          data-focused={focusedCardKey === "forgejo" ? "true" : undefined}
        >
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
                  : "Bind an owner Vault key containing {\"user_name\", \"password\"} for Forgejo (codeberg.org)."}
              </div>
              {!forgejoStatus.configured || forgejoStatus.state === "revoked" ? (
                <div className="px-sidebar-stack" data-testid="forgejo-setup-form">
                  <label className="px-form-row">
                    <span className="px-muted">Vault key</span>
                    <input
                      className="px-input"
                      aria-label="Forgejo Vault Key"
                      placeholder="forgejo.credentials"
                      maxLength={256}
                      autoComplete="off"
                      value={forgejoVaultKey}
                      onChange={(e) => setForgejoVaultKey(e.target.value)}
                    />
                  </label>
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={busyKey !== null || !forgejoVaultKey.trim()}
                      onClick={() => {
                        const vaultKey = forgejoVaultKey.trim();
                        void (async () => {
                          const ok = await runAction(
                            "forgejo:configure",
                            "/api/capabilities/forgejo/connection",
                            {
                              method: "PUT",
                              headers: { "Content-Type": "application/json" },
                              body: JSON.stringify({
                                vault_key: vaultKey,
                                expected_revision: forgejoStatus.revision,
                              }),
                            },
                            "Configured Forgejo connection from Vault key.",
                            "Failed to configure Forgejo connection",
                            setForgejoError,
                          );
                          if (ok) setForgejoVaultKey("");
                        })();
                      }}
                    >
                      <span>Connect Forgejo</span>
                    </PixelButton>
                  </div>
                </div>
              ) : null}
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
        <PixelFrame
          className={`px-editor-card${focusedCardKey === "telegram" ? " px-editor-card--focused" : ""}`}
          data-testid="connector-card-telegram"
          data-focused={focusedCardKey === "telegram" ? "true" : undefined}
        >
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
          {reviewedConnectors.map((connector) => {
            const badge = reviewedConnectorBadge(connector);
            const canConnect = Boolean(pkceAuthMethod(connector) && isWebCockpitOrigin());
            return (
              <li key={connector.connector_id} className="px-list-item">
                <div className="px-row-between">
                  <strong>{connector.display_name || connector.connector_id}</strong>
                  <PixelBadge tone={badge.tone}>{badge.label}</PixelBadge>
                </div>
                {connector.unavailable_reason ? (
                  <div className="px-muted">Unavailable: {connector.unavailable_reason}</div>
                ) : null}
                {connector.connections.length === 0 ? (
                  <div className="px-row-between">
                    <span className="px-muted">No active connections.</span>
                    {canConnect ? (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={busyKey !== null}
                        onClick={() => void handleConnectReviewed(connector, setReviewedError)}
                      >
                        <span>Connect</span>
                      </PixelButton>
                    ) : null}
                  </div>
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
                    {(conn.state === "active" || conn.state === ReviewedConnectionState.Ready) ? (() => {
                      const readCaps = (connector.capabilities ?? []).filter((cap) => cap.kind === "read");
                      if (readCaps.length === 0) return null;
                      const selectedCap = readCaps.find((c) => c.id === grantCapabilityId) ?? readCaps[0];
                      const requiredSelectors = selectedCap.grant_selectors ?? [];
                      const itemSelectors = requiredSelectors.filter((s) => s !== "how_far_back");
                      const needsLookback = requiredSelectors.includes("how_far_back");
                      const canSaveGrant = itemSelectors.every((sel) =>
                        (grantSelectorInputs[sel] ?? "")
                          .split(",")
                          .map((v) => v.trim())
                          .filter(Boolean).length > 0,
                      );
                      return (
                      <div className="px-sidebar-stack">
                        {grantFormConnId === conn.connection_id ? (
                          <PixelFrame
                            variant={FrameVariant.Recessed}
                            className="px-editor-card"
                            data-testid={`connector-grant-form-${conn.connection_id}`}
                          >
                            <div className="px-label">Create Read Grant</div>
                            <label className="px-form-row">
                              <span className="px-muted">Capability</span>
                              <select
                                className="px-select"
                                aria-label="Grant Capability"
                                value={selectedCap.id}
                                onChange={(e) => {
                                  setGrantCapabilityId(e.target.value);
                                  setGrantSelectorInputs({});
                                }}
                              >
                                {readCaps.map((cap) => (
                                  <option key={cap.id} value={cap.id}>
                                    {cap.id}
                                  </option>
                                ))}
                              </select>
                            </label>
                            {needsLookback ? (
                              <label className="px-form-row">
                                <span className="px-muted">Lookback Window (days)</span>
                                <select
                                  className="px-select"
                                  aria-label="Lookback Window"
                                  value={String(grantHowFarBackDays)}
                                  onChange={(e) => setGrantHowFarBackDays(Number(e.target.value))}
                                >
                                  <option value="1">Last 1 day</option>
                                  <option value="7">Last 7 days</option>
                                  <option value="30">Last 30 days</option>
                                </select>
                              </label>
                            ) : null}
                            {itemSelectors.map((sel) => (
                              <label key={sel} className="px-form-row">
                                <span className="px-muted">{sel} (comma-separated)</span>
                                <input
                                  className="px-input"
                                  aria-label={`Grant selector ${sel}`}
                                  placeholder={`e.g. ${sel}-1`}
                                  value={grantSelectorInputs[sel] ?? ""}
                                  onChange={(e) =>
                                    setGrantSelectorInputs((prev) => ({
                                      ...prev,
                                      [sel]: e.target.value,
                                    }))
                                  }
                                />
                              </label>
                            ))}
                            <label className="px-row-gap">
                              <input
                                type="checkbox"
                                aria-label="Allow model egress for this grant"
                                checked={grantModelEgress}
                                onChange={(e) => setGrantModelEgress(e.target.checked)}
                              />
                              <span>Allow model egress for this read grant</span>
                            </label>
                            <div className="px-row-gap">
                              <PixelButton
                                variant={ButtonVariant.Primary}
                                disabled={busyKey !== null || !canSaveGrant}
                                onClick={() => {
                                  const selectorsPayload: Record<string, number | string[]> = {};
                                  if (needsLookback) {
                                    selectorsPayload.how_far_back = grantHowFarBackDays;
                                  }
                                  for (const sel of itemSelectors) {
                                    selectorsPayload[sel] = Array.from(
                                      new Set(
                                        (grantSelectorInputs[sel] ?? "")
                                          .split(",")
                                          .map((v) => v.trim())
                                          .filter(Boolean),
                                      ),
                                    );
                                  }
                                  void runAction(
                                    `grant:create:${conn.connection_id}`,
                                    `/api/connectors/connections/${encodeURIComponent(conn.connection_id)}/grants`,
                                    {
                                      method: "POST",
                                      headers: { "Content-Type": "application/json" },
                                      body: JSON.stringify({
                                        capability_id: selectedCap.id,
                                        expected_connection_revision: conn.revision,
                                        selectors: selectorsPayload,
                                        model_egress_allowed: grantModelEgress,
                                      }),
                                    },
                                    `Created read grant "${selectedCap.id}".`,
                                    "Failed to create connector read grant",
                                    setReviewedError,
                                  ).then((ok) => {
                                    if (ok) setGrantFormConnId(null);
                                  });
                                }}
                              >
                                <span>Save Grant</span>
                              </PixelButton>
                              <PixelButton
                                variant={ButtonVariant.Ghost}
                                disabled={busyKey !== null}
                                onClick={() => setGrantFormConnId(null)}
                              >
                                <span>Cancel</span>
                              </PixelButton>
                            </div>
                          </PixelFrame>
                        ) : (
                          <div className="px-row-gap">
                            <PixelButton
                              variant={ButtonVariant.Secondary}
                              disabled={busyKey !== null}
                              onClick={() => {
                                setGrantFormConnId(conn.connection_id);
                                setGrantCapabilityId(readCaps[0].id);
                                setGrantHowFarBackDays(7);
                                setGrantSelectorInputs({});
                                setGrantModelEgress(false);
                              }}
                            >
                              <span>Grant Read Access</span>
                            </PixelButton>
                          </div>
                        )}
                      </div>
                      );
                    })() : null}
                  </div>
                ))
              )}
            </li>
            );
          })}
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

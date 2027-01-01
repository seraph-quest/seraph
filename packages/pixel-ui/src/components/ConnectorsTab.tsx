import { useCallback, useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  DedicatedBrowserProfileState,
  FrameVariant,
  HostPlatform,
  McpCardState,
  PixelIconName,
  ReviewedConnectionState,
  SettingsSection,
  type CalendarConnectionItem,
  type DedicatedBrowserProfileSummary,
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
import { AddCapabilityWizard } from "./AddCapabilityWizard";
import { DedicatedBrowserProfileCard } from "./DedicatedBrowserProfileCard";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export interface ConnectorsTabProps {
  bridge: SeraphHostBridge;
  focusTarget?: string | null;
  mobileLocked?: boolean | null;
  onOpenAccountRecovery?: () => void;
  onOpenSettings?: (section?: SettingsSection, focusTarget?: string) => void;
}

const MCP_RESEARCH_TEMPLATES = [
  {
    name: "leitro-research",
    label: "Leitro Research",
    defaultUrl: "https://mcp.leitro.example/mcp",
    description: "Read-only research notes from your Leitro MCP server.",
  },
  {
    name: "gleanly-research",
    label: "Gleanly Research",
    defaultUrl: "https://mcp.gleanly.example/mcp",
    description: "Read-only research sources from your Gleanly MCP server.",
  },
] as const;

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

export function ConnectorsTab({
  bridge,
  focusTarget,
  mobileLocked,
  onOpenAccountRecovery,
  onOpenSettings,
}: ConnectorsTabProps) {
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [addDrawerOpen, setAddDrawerOpen] = useState(false);
  const [wizardOpen, setWizardOpen] = useState(false);
  const [detectedMobileLocked, setDetectedMobileLocked] = useState<boolean | null>(
    mobileLocked ?? null,
  );
  const [forgejoUserName, setForgejoUserName] = useState("");
  const [forgejoToken, setForgejoToken] = useState("");
  const [forgejoVaultKey, setForgejoVaultKey] = useState("");
  const focusedCardKey = normalizeFocusCardKey(focusTarget);
  const tabRootRef = useRef<HTMLDivElement | null>(null);

  const [browserProfile, setBrowserProfile] = useState<DedicatedBrowserProfileSummary | null>(null);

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
  const [mcpEditUrls, setMcpEditUrls] = useState<Record<string, string>>({});
  const [mcpTokenInputs, setMcpTokenInputs] = useState<Record<string, string>>({});
  const [mcpTemplateUrls, setMcpTemplateUrls] = useState<Record<string, string>>({});
  const [mcpTemplateTokens, setMcpTemplateTokens] = useState<Record<string, string>>({});

  const [installName, setInstallName] = useState("");
  const [installUrl, setInstallUrl] = useState("");
  const [installDescription, setInstallDescription] = useState("");
  const [grantFormConnId, setGrantFormConnId] = useState<string | null>(null);
  const [grantCapabilityId, setGrantCapabilityId] = useState("");
  const [grantHowFarBackDays, setGrantHowFarBackDays] = useState<number>(7);
  const [grantSelectorInputs, setGrantSelectorInputs] = useState<Record<string, string>>({});
  const [grantModelEgress, setGrantModelEgress] = useState(false);

  const loadSeqRef = useRef(0);
  const effectiveMobileLocked = mobileLocked !== undefined ? mobileLocked : detectedMobileLocked;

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
      if (!isCurrent()) return;
      setDetectedMobileLocked(paired);
      if (paired) return;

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
        bridge.apiFetch("/api/browser/dedicated-profile", { cache: "no-store" }),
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
        browserProfileRes,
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
            setMcpEditUrls((prev) => {
              const next: Record<string, string> = {};
              for (const card of cards) {
                next[card.server] = prev[card.server] ?? card.url ?? "";
              }
              return next;
            });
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

      // Browser Lane status (optional; ignore 404/unavailable gracefully so unconfigured stays in drawer)
      if (browserProfileRes.status === "fulfilled" && browserProfileRes.value.ok) {
        try {
          const data = (await browserProfileRes.value.json()) as DedicatedBrowserProfileSummary;
          if (isCurrent() && data && typeof data === "object") {
            setBrowserProfile(data);
          }
        } catch {
          if (isCurrent()) setBrowserProfile(null);
        }
      } else if (isCurrent()) {
        setBrowserProfile(null);
      }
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

  const handleSaveMcpUrl = async (card: McpConnectorCard) => {
    const nextUrl = (mcpEditUrls[card.server] ?? card.url ?? "").trim();
    if (!nextUrl) {
      setMcpError("Enter a valid endpoint URL.");
      return;
    }
    await runAction(
      `mcp:url:${card.server}`,
      `/api/mcp/servers/${encodeURIComponent(card.server)}`,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: nextUrl }),
      },
      `Updated endpoint URL for ${card.display_name}.`,
      "Failed to update MCP endpoint URL",
      setMcpError,
      card.server,
    );
  };

  const handleSaveMcpToken = async (card: McpConnectorCard) => {
    const rawToken = (mcpTokenInputs[card.server] ?? "").trim();
    if (!rawToken) {
      setMcpError("Paste an access token first.");
      return;
    }
    // Clear write-only token from React state immediately on submit.
    setMcpTokenInputs((prev) => ({ ...prev, [card.server]: "" }));
    await runAction(
      `mcp:token:${card.server}`,
      `/api/connectors/mcp/${encodeURIComponent(card.server)}/credential`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: rawToken }),
      },
      `Saved token for ${card.display_name} in your encrypted Vault.`,
      "Failed to save MCP token",
      setMcpError,
      card.server,
    );
  };

  const handleInstallMcpTemplate = async (
    template: (typeof MCP_RESEARCH_TEMPLATES)[number],
  ) => {
    const url = (mcpTemplateUrls[template.name] ?? "").trim();
    const rawToken = (mcpTemplateTokens[template.name] ?? "").trim();
    if (!url) {
      setMcpError(`Enter an endpoint URL for ${template.label}.`);
      return;
    }
    // Clear write-only token immediately before awaiting network calls.
    if (rawToken) {
      setMcpTemplateTokens((prev) => ({ ...prev, [template.name]: "" }));
    }
    setBusyKey(`mcp:tpl:${template.name}`);
    setMcpError(null);
    setNotice(null);
    try {
      const installResp = await bridge.apiFetch("/api/connectors/mcp", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: template.name,
          url,
          description: template.description,
        }),
      });
      if (!installResp.ok) {
        setMcpError(await readApiError(installResp, `Failed to add ${template.label}`));
        return;
      }
      if (rawToken) {
        const tokenResp = await bridge.apiFetch(
          `/api/connectors/mcp/${encodeURIComponent(template.name)}/credential`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token: rawToken }),
          },
        );
        if (!tokenResp.ok) {
          setMcpError(await readApiError(tokenResp, `Added ${template.label}, but failed to save token`));
          await loadAll();
          return;
        }
      }
      setNotice(
        rawToken
          ? `Added ${template.label} with your token saved. Turn it on when ready.`
          : `Added ${template.label} (turned off, no tools allowed).`,
      );
      await loadAll();
    } catch (err) {
      setMcpError(humanizeError(err instanceof Error ? err.message : String(err)).summary);
    } finally {
      setBusyKey(null);
    }
  };

  const handleCopyGhCommand = async () => {
    const cmd = "gh auth login";
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(cmd);
        setNotice(`Copied command: ${cmd}`);
      } else {
        setNotice(`Run this command: ${cmd}`);
      }
    } catch {
      setNotice(`Run this command: ${cmd}`);
    }
  };

  const handleOpenDesktopOAuth = (
    serviceLabel: string,
    focusKey: "gmail" | "calendar",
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
    const targetUrl = `${safeOrigin}/?settings=connectors&focus=${encodeURIComponent(focusKey)}`;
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

  const gmailNeedsAttention = Boolean(mailError) || mailConnections.some((c) => c.state !== "active" && c.state !== "revoked");
  const gmailActive = mailConnections.some((c) => c.state === "active");
  const showGmailInMain = gmailActive || mailConnections.length > 0 || gmailNeedsAttention || focusedCardKey === "gmail";

  const calendarActive = calendarConnections.some((c) => c.state === "active");
  const showCalendarInMain = calendarActive || calendarConnections.length > 0 || Boolean(calendarError) || focusedCardKey === "calendar";

  const ghNeedsOwnership = Boolean(
    githubStatus?.ownership_required || /no ownership identity|not linked|no account link/i.test(githubStatus?.message ?? ""),
  );
  const showGithubInMain =
    githubStatus?.source?.state === "active"
    || githubStatus?.source?.state === "blocked"
    || githubStatus?.source?.state === "failed"
    || ghNeedsOwnership
    || Boolean(githubError)
    || focusedCardKey === "github";

  const showForgejoInMain =
    Boolean(forgejoStatus?.configured && forgejoStatus.state !== "revoked")
    || Boolean(forgejoError)
    || focusedCardKey === "forgejo";

  const showTelegramInMain =
    Boolean(telegramStatus?.configured || telegramStatus?.pairing_state === "awaiting_start")
    || Boolean(telegramError)
    || focusedCardKey === "telegram";

  const browserLaneVisibleInMain = Boolean(
    browserProfile
    && (
      browserProfile.configured
      || browserProfile.kill_switch_active
      || browserProfile.unclosed_session_id
      || browserProfile.state === DedicatedBrowserProfileState.Active
      || browserProfile.state === DedicatedBrowserProfileState.Ready
    ),
  );

  const activeReviewedConnectors = reviewedConnectors.filter(
    (c) =>
      c.connections.length > 0
      || (c.enabled && Boolean(c.unavailable_reason)),
  );
  const unconfiguredReviewedConnectors = reviewedConnectors.filter(
    (c) => !activeReviewedConnectors.includes(c),
  );

  const activeMcpCards = mcpCards.filter(
    (card) =>
      card.enabled
      || card.connected
      || card.allowed_count > 0
      || card.state === McpCardState.ServerDown
      || card.state === McpCardState.OnNoTools,
  );
  const installedMcpNames = new Set(mcpCards.map((card) => card.server));
  const inactiveMcpCards = mcpCards.filter((card) => !activeMcpCards.includes(card));
  const availableMcpTemplates = MCP_RESEARCH_TEMPLATES.filter(
    (tpl) => !installedMcpNames.has(tpl.name),
  );

  const renderGoogleSetupCard = (
    kind: "gmail" | "calendar",
    title: string,
    connections: Array<{ connection_id: string; label?: string; state: string; revision: number; scope_status?: string }>,
    sectionError: string | null,
    setSectionError: (msg: string | null) => void,
    reviewedItem?: ReviewedConnectorItem,
  ) => {
    const isMail = kind === "gmail";
    const apiBase = isMail ? "/api/capabilities/mail/connections" : "/api/calendar/connections";
    const canStartPkce = Boolean(pkceAuthMethod(reviewedItem) && isWebCockpitOrigin());
    const callbackUrl = oauthCallbackUrl();
    return (
      <PixelFrame
        key={kind}
        className={`px-editor-card${focusedCardKey === kind ? " px-editor-card--focused" : ""}`}
        data-testid={`connector-card-${kind}`}
        data-focused={focusedCardKey === kind ? "true" : undefined}
      >
        <div className="px-row-between">
          <strong>{title}</strong>
          <PixelBadge tone={connections.some((c) => c.state === "active") ? BadgeTone.Ready : BadgeTone.Off}>
            {connections.some((c) => c.state === "active") ? "Active" : "Not Connected"}
          </PixelBadge>
        </div>
        {sectionError ? <div className="px-muted">{sectionError}</div> : null}
        {connections.length === 0 ? (
          <div className="px-sidebar-stack">
            <div className="px-muted">No {title} connections configured.</div>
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
                    onClick={() => handleOpenDesktopOAuth(title, kind, setSectionError)}
                    data-testid={`${kind}-desktop-oauth-btn`}
                  >
                    <span>Open in Browser to Sign In</span>
                  </PixelButton>
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    disabled={loading || busyKey !== null}
                    onClick={() => void loadAll()}
                    data-testid={`${kind}-check-status-btn`}
                  >
                    <span>Check Status</span>
                  </PixelButton>
                </div>
              </>
            ) : (
              <>
                {canStartPkce ? (
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Primary}
                      disabled={busyKey !== null}
                      onClick={() => reviewedItem && void handleConnectReviewed(reviewedItem, setSectionError)}
                    >
                      <span>Connect {title}</span>
                    </PixelButton>
                    {callbackUrl ? (
                      <PixelButton
                        variant={ButtonVariant.Ghost}
                        disabled={busyKey !== null}
                        onClick={() => void handleCopyCallbackUrl()}
                      >
                        <span>Copy Callback URL</span>
                      </PixelButton>
                    ) : null}
                  </div>
                ) : (
                  <div className="px-sidebar-stack" data-testid={`${kind}-setup-checklist`}>
                    <div className="px-muted"><strong>Setup needed before signing in:</strong></div>
                    <ul className="px-list" style={{ margin: 0 }}>
                      <li className="px-muted">Enable the {title} connector on your Seraph server.</li>
                      <li className="px-muted">Set <code>GOOGLE_OAUTH_CLIENT_ID</code> and <code>GOOGLE_OAUTH_CLIENT_SECRET</code> in your server config.</li>
                      <li className="px-muted">
                        Add this callback URL in Google Cloud Console:{" "}
                        <code>{callbackUrl || "your HTTPS cockpit origin + /connectors/callback"}</code>
                      </li>
                    </ul>
                    {callbackUrl ? (
                      <div className="px-row-gap">
                        <PixelButton
                          variant={ButtonVariant.Ghost}
                          disabled={busyKey !== null}
                          onClick={() => void handleCopyCallbackUrl()}
                        >
                          <span>Copy Callback URL</span>
                        </PixelButton>
                      </div>
                    ) : null}
                  </div>
                )}
              </>
            )}
          </div>
        ) : (
          <ul className="px-list">
            {connections.map((conn) => {
              const activeConsents = isMail
                ? mailConsents.filter(
                  (c) =>
                    c.connection_id === conn.connection_id
                    && c.state === "active"
                    && c.source_read_allowed
                    && isFutureIso(c.expires_at),
                ).length
                : 0;
              return (
                <li key={conn.connection_id} className="px-list-item">
                  <div className="px-row-between">
                    <span>{conn.label || conn.connection_id}</span>
                    <PixelBadge tone={connectionBadgeTone(conn.state)}>{conn.state}</PixelBadge>
                  </div>
                  {isMail ? (
                    <div className="px-muted">
                      Scope: {conn.scope_status} · Active consents: {activeConsents}
                    </div>
                  ) : null}
                  <div className="px-row-gap">
                    <PixelButton
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null || conn.state === "revoked"}
                      onClick={() =>
                        void runAction(
                          `${kind}:verify:${conn.connection_id}`,
                          `${apiBase}/${encodeURIComponent(conn.connection_id)}/verify`,
                          {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify(
                              isMail
                                ? {
                                  expected_revision: conn.revision,
                                  request_uuid: makeIdempotencyKey("mail-verify"),
                                }
                                : {
                                  expected_revision: conn.revision,
                                  idempotency_key: makeIdempotencyKey("cal-verify"),
                                },
                            ),
                          },
                          `Verified ${title} connection "${conn.label || conn.connection_id}".`,
                          `Failed to verify ${title} connection`,
                          setSectionError,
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
                          `${kind}:delete:${conn.connection_id}`,
                          `${apiBase}/${encodeURIComponent(conn.connection_id)}`,
                          {
                            method: "DELETE",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                              expected_revision: conn.revision,
                              idempotency_key: makeIdempotencyKey(isMail ? "mail-disconnect" : "cal-disconnect"),
                            }),
                          },
                          `Disconnected ${title} connection "${conn.label || conn.connection_id}".`,
                          `Failed to disconnect ${title} connection`,
                          setSectionError,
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
    );
  };

  const renderGithubCard = () => (
    <PixelFrame
      key="github"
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
              : ghNeedsOwnership
                ? "This browser sign-in isn't linked to your Seraph account recovery yet."
                : githubStatus.message
                  || (seraphHostLabel
                    ? `Run 'gh auth login' on your Seraph host (${seraphHostLabel}), then click Check gh login.`
                    : "Run 'gh auth login' on your Seraph host, then click Check gh login.")}
          </div>
          {ghNeedsOwnership ? (
            <div className="px-sidebar-stack" role="note" data-testid="github-ownership-guidance">
              <div className="px-muted">
                Link your account recovery to unlock GitHub Activity from this browser.
              </div>
              <details className="px-muted">
                <summary style={{ cursor: "pointer" }}>Advanced details</summary>
                <span>GitHub Activity binds to your operator ownership identity.</span>
              </details>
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
              variant={ButtonVariant.Ghost}
              disabled={busyKey !== null}
              data-testid="github-copy-gh-cmd"
              onClick={() => void handleCopyGhCommand()}
            >
              <span>Copy gh auth login</span>
            </PixelButton>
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
  );

  const renderForgejoCard = () => (
    <PixelFrame
      key="forgejo"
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
              ? `Login: ${forgejoStatus.provider_login || "unverified"} · Read access: ${forgejoStatus.read_consent_active ? "active" : "off"}`
              : "Connect your Forgejo (codeberg.org) account. Your password or token is saved straight into your encrypted Vault."}
          </div>
          {!forgejoStatus.configured || forgejoStatus.state === "revoked" ? (
            <div className="px-sidebar-stack" data-testid="forgejo-setup-form">
              <label className="px-form-row">
                <span className="px-muted">Username</span>
                <input
                  className="px-input"
                  aria-label="Forgejo Username"
                  placeholder="your-username"
                  maxLength={128}
                  autoComplete="off"
                  value={forgejoUserName}
                  onChange={(e) => setForgejoUserName(e.target.value)}
                />
              </label>
              <label className="px-form-row">
                <span className="px-muted">Access token or password</span>
                <input
                  className="px-input"
                  type="password"
                  aria-label="Forgejo Access Token"
                  placeholder="Paste token or password"
                  maxLength={512}
                  autoComplete="new-password"
                  value={forgejoToken}
                  onChange={(e) => setForgejoToken(e.target.value)}
                />
              </label>
              <div className="px-row-gap">
                <PixelButton
                  variant={ButtonVariant.Primary}
                  disabled={busyKey !== null || !forgejoUserName.trim() || forgejoToken.length < 8}
                  onClick={() => {
                    const userName = forgejoUserName.trim();
                    const token = forgejoToken;
                    // Clear write-only secret state immediately on submit.
                    setForgejoToken("");
                    void runAction(
                      "forgejo:configure",
                      "/api/capabilities/forgejo/connection",
                      {
                        method: "PUT",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                          user_name: userName,
                          token,
                          expected_revision: forgejoStatus.revision,
                        }),
                      },
                      "Connected Forgejo account securely.",
                      "Failed to connect Forgejo",
                      setForgejoError,
                    ).then((ok) => {
                      if (ok) setForgejoUserName("");
                    });
                  }}
                >
                  <span>Connect Forgejo</span>
                </PixelButton>
              </div>
              <details className="px-muted">
                <summary style={{ cursor: "pointer" }}>Advanced: use existing Vault key</summary>
                <div className="px-sidebar-stack" style={{ marginTop: "0.4rem" }}>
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
                      variant={ButtonVariant.Secondary}
                      disabled={busyKey !== null || !forgejoVaultKey.trim()}
                      onClick={() => {
                        const vaultKey = forgejoVaultKey.trim();
                        void runAction(
                          "forgejo:configure-vault",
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
                        ).then((ok) => {
                          if (ok) setForgejoVaultKey("");
                        });
                      }}
                    >
                      <span>Use Vault Key</span>
                    </PixelButton>
                  </div>
                </div>
              </details>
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
  );

  const renderTelegramCard = () => (
    <PixelFrame
      key="telegram"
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
  );

  const renderMcpCard = (card: McpConnectorCard) => {
    const readOnly = Boolean(card.packaged || card.editable === false);
    const draft = mcpDraftTools[card.server] ?? {};
    const urlDraft = mcpEditUrls[card.server] ?? card.url ?? "";
    const tokenDraft = mcpTokenInputs[card.server] ?? "";
    return (
      <li key={card.server} className="px-list-item" data-testid={`mcp-card-${card.server}`}>
        <div className="px-row-between">
          <strong>{card.display_name || card.server}</strong>
          <div className="px-row-gap">
            {card.packaged ? <PixelBadge tone={BadgeTone.Off}>Packaged</PixelBadge> : card.editable === false ? <PixelBadge tone={BadgeTone.Off}>Managed</PixelBadge> : null}
            {card.credential_configured ? <PixelBadge tone={BadgeTone.Ready}>Token saved</PixelBadge> : null}
            <PixelBadge tone={mcpStateBadgeTone(card.state)}>{mcpStateLabel(card.state)}</PixelBadge>
          </div>
        </div>
        <div className="px-muted">
          Server: {card.server} · Allowed tools: {card.allowed_count} · Discovered: {card.tools.length}
        </div>
        {!readOnly ? (
          <div className="px-sidebar-stack">
            <label className="px-form-row">
              <span className="px-muted">Endpoint URL</span>
              <input
                className="px-input"
                aria-label={`MCP URL for ${card.server}`}
                placeholder="https://example.com/mcp"
                value={urlDraft}
                onChange={(e) =>
                  setMcpEditUrls((prev) => ({ ...prev, [card.server]: e.target.value }))
                }
              />
            </label>
            <div className="px-muted">
              Changing the URL clears allowed tools and pinned approvals until you review them again.
            </div>
            <label className="px-form-row">
              <span className="px-muted">Access token (write-only)</span>
              <input
                className="px-input"
                type="password"
                aria-label={`MCP Token for ${card.server}`}
                placeholder={card.credential_configured ? "Paste new token to replace" : "Paste bearer token"}
                autoComplete="new-password"
                value={tokenDraft}
                onChange={(e) =>
                  setMcpTokenInputs((prev) => ({ ...prev, [card.server]: e.target.value }))
                }
              />
            </label>
            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Secondary}
                disabled={busyKey !== null || !urlDraft.trim()}
                onClick={() => void handleSaveMcpUrl(card)}
              >
                <span>Save URL</span>
              </PixelButton>
              <PixelButton
                variant={ButtonVariant.Secondary}
                disabled={busyKey !== null || !tokenDraft.trim()}
                onClick={() => void handleSaveMcpToken(card)}
              >
                <span>Save Token</span>
              </PixelButton>
            </div>
          </div>
        ) : null}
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
  };

  const renderReviewedConnectorItem = (connector: ReviewedConnectorItem) => {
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
  };

  const mainPersonalCards = [
    showGmailInMain ? renderGoogleSetupCard("gmail", "Gmail", mailConnections, mailError, setMailError, gmailReviewed) : null,
    showCalendarInMain ? renderGoogleSetupCard("calendar", "Google Calendar", calendarConnections, calendarError, setCalendarError, calendarReviewed) : null,
    showGithubInMain ? renderGithubCard() : null,
    showForgejoInMain ? renderForgejoCard() : null,
    showTelegramInMain ? renderTelegramCard() : null,
  ].filter(Boolean);

  const drawerPersonalCards = [
    !showGmailInMain ? renderGoogleSetupCard("gmail", "Gmail", mailConnections, mailError, setMailError, gmailReviewed) : null,
    !showCalendarInMain ? renderGoogleSetupCard("calendar", "Google Calendar", calendarConnections, calendarError, setCalendarError, calendarReviewed) : null,
    !showGithubInMain ? renderGithubCard() : null,
    !showForgejoInMain ? renderForgejoCard() : null,
    !showTelegramInMain ? renderTelegramCard() : null,
  ].filter(Boolean);

  return (
    <div ref={tabRootRef} className="px-sidebar-stack" data-testid="connectors-tab">
      <div className="px-row-between">
        <span className="px-label">Connections Hub</span>
        <div className="px-row-gap">
          <PixelButton
            variant={ButtonVariant.Primary}
            data-testid="add-connection-btn"
            onClick={() => {
              setAddDrawerOpen((open) => {
                if (open) {
                  setForgejoToken("");
                  setMcpTokenInputs({});
                  setMcpTemplateTokens({});
                  setTelegramTokenInput("");
                }
                return !open;
              });
            }}
          >
            <span>{addDrawerOpen ? "Close Add Connection" : "+ Add Connection"}</span>
          </PixelButton>
          <PixelButton
            variant={ButtonVariant.Ghost}
            disabled={loading || busyKey !== null}
            onClick={() => void loadAll()}
          >
            <PixelIcon name={PixelIconName.Refresh} />
            <span>{loading ? "Refreshing…" : "Refresh Hub"}</span>
          </PixelButton>
        </div>
      </div>

      {notice ? <div className="px-muted" data-testid="connectors-notice">{notice}</div> : null}

      {/* Active / Configured / Needs-Attention Connections */}
      <div className="px-label">Active &amp; Needs Attention</div>
      {mainPersonalCards.length === 0 && !browserLaneVisibleInMain && activeReviewedConnectors.length === 0 && activeMcpCards.length === 0 ? (
        <div className="px-muted" data-testid="connections-empty-state">
          No connections set up yet. Click <strong>+ Add Connection</strong> to connect an account, research server, or browser profile.
        </div>
      ) : null}

      {mainPersonalCards.length > 0 ? (
        <div className="px-editor-grid">{mainPersonalCards}</div>
      ) : null}

      {browserLaneVisibleInMain ? (
        <DedicatedBrowserProfileCard bridge={bridge} mobileLocked={effectiveMobileLocked} />
      ) : null}

      {reviewedError ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted">{reviewedError}</div>
        </PixelFrame>
      ) : null}
      {activeReviewedConnectors.length > 0 ? (
        <>
          <div className="px-label">Connected Services ({activeReviewedConnectors.length})</div>
          <ul className="px-list" data-testid="reviewed-connectors-list">
            {activeReviewedConnectors.map(renderReviewedConnectorItem)}
          </ul>
        </>
      ) : null}

      {mcpError ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted">{mcpError}</div>
        </PixelFrame>
      ) : null}
      {activeMcpCards.length > 0 ? (
        <>
          <div className="px-label">Active MCP Tool Servers ({activeMcpCards.length})</div>
          <ul className="px-list" data-testid="mcp-cards-list">
            {activeMcpCards.map(renderMcpCard)}
          </ul>
        </>
      ) : null}

      {/* + Add Connection Drawer */}
      {addDrawerOpen ? (
        <PixelFrame variant={FrameVariant.Gold} className="px-editor-card" data-testid="add-connection-drawer">
          <div className="px-row-between">
            <span className="px-label">Add Connection</span>
            <PixelButton
              variant={ButtonVariant.Secondary}
              data-testid="open-edge-capability-wizard-btn"
              onClick={() => setWizardOpen(true)}
            >
              <span>Add Device / Edge Capability</span>
            </PixelButton>
          </div>

          {drawerPersonalCards.length > 0 ? (
            <>
              <div className="px-label">Personal Accounts</div>
              <div className="px-editor-grid">{drawerPersonalCards}</div>
            </>
          ) : null}

          {!browserLaneVisibleInMain ? (
            <>
              <div className="px-label">Dedicated Browser Lane</div>
              <DedicatedBrowserProfileCard bridge={bridge} mobileLocked={effectiveMobileLocked} />
            </>
          ) : null}

          {unconfiguredReviewedConnectors.length > 0 ? (
            <>
              <div className="px-label">Optional Services ({unconfiguredReviewedConnectors.length})</div>
              <ul className="px-list" data-testid="optional-reviewed-connectors-list">
                {unconfiguredReviewedConnectors.map(renderReviewedConnectorItem)}
              </ul>
            </>
          ) : null}

          {availableMcpTemplates.length > 0 ? (
            <>
              <div className="px-label">Research MCP Templates</div>
              <div className="px-editor-grid">
                {availableMcpTemplates.map((tpl) => (
                  <PixelFrame
                    key={tpl.name}
                    className="px-editor-card"
                    data-testid={`mcp-template-${tpl.name}`}
                  >
                    <strong>{tpl.label}</strong>
                    <div className="px-muted">{tpl.description}</div>
                    <label className="px-form-row">
                      <span className="px-muted">Endpoint URL</span>
                      <input
                        className="px-input"
                        aria-label={`${tpl.label} URL`}
                        placeholder={tpl.defaultUrl}
                        value={mcpTemplateUrls[tpl.name] ?? ""}
                        onChange={(e) =>
                          setMcpTemplateUrls((prev) => ({ ...prev, [tpl.name]: e.target.value }))
                        }
                      />
                    </label>
                    <label className="px-form-row">
                      <span className="px-muted">Access token (optional, write-only)</span>
                      <input
                        className="px-input"
                        type="password"
                        aria-label={`${tpl.label} Token`}
                        placeholder="Paste bearer token"
                        autoComplete="new-password"
                        value={mcpTemplateTokens[tpl.name] ?? ""}
                        onChange={(e) =>
                          setMcpTemplateTokens((prev) => ({ ...prev, [tpl.name]: e.target.value }))
                        }
                      />
                    </label>
                    <div className="px-row-gap">
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={busyKey !== null || !(mcpTemplateUrls[tpl.name] ?? "").trim()}
                        onClick={() => void handleInstallMcpTemplate(tpl)}
                      >
                        <span>Add {tpl.label}</span>
                      </PixelButton>
                    </div>
                  </PixelFrame>
                ))}
              </div>
            </>
          ) : null}

          {inactiveMcpCards.length > 0 ? (
            <>
              <div className="px-label">Disabled MCP Cards ({inactiveMcpCards.length})</div>
              <ul className="px-list" data-testid="inactive-mcp-cards-list">
                {inactiveMcpCards.map(renderMcpCard)}
              </ul>
            </>
          ) : null}

          <PixelFrame className="px-editor-card" data-testid="mcp-install-form">
            <div className="px-label">Add Custom MCP Server Card (starts off, 0 tools allowed)</div>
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
        </PixelFrame>
      ) : null}

      <AddCapabilityWizard
        bridge={bridge}
        open={wizardOpen}
        mobileLocked={effectiveMobileLocked}
        onClose={() => setWizardOpen(false)}
        onOpenSettings={onOpenSettings}
        onCompleted={() => void loadAll()}
      />
    </div>
  );
}

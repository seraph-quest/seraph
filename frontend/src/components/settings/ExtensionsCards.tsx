import { useCallback, useEffect, useRef, useState } from "react";

import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { connectorsApi } from "../../lib/connectorsApi";
import { mcpInstallFailure } from "../../lib/mcpInstall";
import { useChatStore } from "../../stores/chatStore";
import {
  AccountCard, cardButton, markLastSeen, markMaybeStale, SettingsGroup, settingsActionClass, useCardDetails, type CardState,
} from "./settingsLayout";

/**
 * The Extensions tab (#1280, design §1 and §3): three cards, Skills, Find more
 * (the old Discover) and MCP servers. Each leads with one plain line and at
 * most one button that only re-reads or opens Details; the per-row on/off
 * switches and Install stay on top. The tab mounts only while it is shown, so
 * none of its reads start before then.
 */

export interface SkillInfo {
  name: string;
  description: string;
  requires_tools: string[];
  user_invocable: boolean;
  enabled: boolean;
  pinned_digest?: string | null;
}

export interface SkillDraftInfo {
  draft_id: string;
  skill_name: string;
  file_name: string;
  description: string;
  source_kind?: "trace" | "import";
  requires_tools: string[];
  declared_permissions: string[];
  elevated_permissions: string[];
  unified_diff: string;
  is_update: boolean;
  status: "pending_review" | "activated" | "rejected";
  revision: number;
  draft_digest: string;
}

export interface CatalogItem {
  name: string;
  catalog_id?: string;
  type: "skill" | "mcp_server" | "extension_pack";
  description: string;
  category: string;
  requires_tools: string[];
  installed: boolean;
  bundled: boolean;
  contribution_types?: string[];
  update_available?: boolean;
  status?: string;
}

export interface McpServer {
  name: string;
  url: string;
  enabled: boolean;
  connected: boolean;
  tool_count: number;
  description: string;
  status: "disconnected" | "connected" | "auth_required" | "error";
  status_message: string | null;
  has_headers: boolean;
  auth_hint: string;
}

/** DOM ids the card buttons land on. */
export const skillDetailsId = (name: string) => `skill-details-${name}`;
export const findMoreDetailsId = (key: string) => `find-more-details-${key}`;
export const mcpDetailsId = (name: string) => `mcp-details-${name}`;
export const mcpSetupId = (name: string) => `mcp-setup-${name}`;
export const ADD_SERVER_FIELD_ID = "mcp-add-server-name";

const plural = (count: number, word: string) => `${count} ${word}${count === 1 ? "" : "s"}`;
const itemKey = (item: CatalogItem) => item.catalog_id ?? item.name;
/**
 * Plain words for why the catalog holds an extension pack back. The catalog
 * sends "ready" or "degraded" today; anything else reads as its words.
 */
const CATALOG_STATUS_WORDS: Record<string, string> = {
  degraded: "the catalog found problems with it",
};
export function catalogStatusWords(status: string | undefined): string {
  if (!status) return "the catalog doesn't say why";
  return CATALOG_STATUS_WORDS[status] ?? `the catalog marks it ${status.replace(/_/g, " ")}`;
}

/** An extension pack the catalog marks as not ready can't be installed. */
const installable = (item: CatalogItem) => item.type !== "extension_pack" || item.status === undefined || item.status === "ready";

// ---------------------------------------------------------------- Card states

type SkillsCard = CardState<"checking" | "unreadable" | "none" | "on" | "off">;

/**
 * The Skills card. `loaded` says a read has succeeded at least once;
 * `readFailed` that the latest read failed; `actionFailed` that the latest
 * switch or reload did not go through.
 */
export function skillsCard(skills: SkillInfo[], loaded: boolean, readFailed: boolean, actionFailed = false): SkillsCard {
  if (!loaded) {
    return readFailed
      ? { kind: "unreadable", status: "Seraph can't read the skills.", tone: "bad", action: "Try again", retry: true }
      : { kind: "checking", status: "Checking skills…", tone: "off" };
  }
  const card = skillsListCard(skills);
  if (readFailed) return markLastSeen(card);
  return actionFailed ? markMaybeStale(card) : card;
}

function skillsListCard(skills: SkillInfo[]): SkillsCard {
  if (skills.length === 0) return { kind: "none", status: "No skills yet.", tone: "off" };
  const on = skills.filter((skill) => skill.enabled).length;
  if (on === 0) return { kind: "off", status: skills.length === 1 ? "1 skill, off." : `${skills.length} skills, all off.`, tone: "off" };
  return { kind: "on", status: `${plural(skills.length, "skill")}, ${on} on.`, tone: "good" };
}

type FindMoreCard = CardState<"checking" | "unreadable" | "none" | "cannot-install" | "list">;

/** The Find more card: what the catalog offers, and what is already installed. */
export function findMoreCard(items: CatalogItem[], loaded: boolean, readFailed: boolean, actionFailed = false): FindMoreCard {
  if (!loaded) {
    return readFailed
      ? { kind: "unreadable", status: "Seraph can't read the list of extensions.", tone: "bad", action: "Try again", retry: true }
      : { kind: "checking", status: "Checking what you can add…", tone: "off" };
  }
  const card = findMoreListCard(items);
  if (readFailed) return markLastSeen(card);
  return actionFailed ? markMaybeStale(card) : card;
}

function findMoreListCard(items: CatalogItem[]): FindMoreCard {
  if (items.length === 0) return { kind: "none", status: "Nothing to add right now.", tone: "off" };
  const installed = items.filter((item) => item.installed).length;
  const updates = items.filter((item) => item.installed && item.update_available).length;
  const status = [
    `${plural(items.length, "extension")}, ${installed} installed.`,
    updates === 0 ? "" : updates === 1 ? "1 has an update." : `${updates} have updates.`,
  ].filter(Boolean).join(" ");
  const blocked = items.filter((item) => !item.installed && !installable(item));
  if (blocked.length > 0) {
    return {
      kind: "cannot-install",
      status,
      tone: "warn",
      detail: `${blocked.length === 1 ? "1 can't" : `${blocked.length} can't`} be installed. The reason is under Details.`,
      action: "Review",
      reveal: findMoreDetailsId(itemKey(blocked[0])),
    };
  }
  return { kind: "list", status, tone: installed > 0 ? "good" : "off" };
}

type McpCard = CardState<"checking" | "unreadable" | "none" | "needs-token" | "cannot-connect" | "off" | "on">;

/** The MCP servers card: how many are set up and connected, and what needs a hand. */
export function mcpCard(servers: McpServer[], loaded: boolean, readFailed: boolean, actionFailed = false): McpCard {
  if (!loaded) {
    return readFailed
      ? { kind: "unreadable", status: "Seraph can't read the MCP servers.", tone: "bad", action: "Try again", retry: true }
      : { kind: "checking", status: "Checking MCP servers…", tone: "off" };
  }
  const card = mcpListCard(servers);
  if (readFailed) return markLastSeen(card);
  return actionFailed ? markMaybeStale(card) : card;
}

function mcpListCard(servers: McpServer[]): McpCard {
  const addServer = { action: "Add server", reveal: ADD_SERVER_FIELD_ID };
  if (servers.length === 0) return { kind: "none", status: "No MCP servers yet.", tone: "off", ...addServer };
  const on = servers.filter((server) => server.enabled);
  const needToken = on.filter((server) => server.status === "auth_required");
  if (needToken.length > 0) {
    return {
      kind: "needs-token",
      status: needToken.length === 1 ? "1 server needs a token." : `${needToken.length} servers need a token.`,
      tone: "warn",
      action: "Set up",
      reveal: mcpSetupId(needToken[0].name),
    };
  }
  const failing = on.filter((server) => server.status === "error");
  if (failing.length > 0) {
    return {
      kind: "cannot-connect",
      status: failing.length === 1 ? "1 server can't connect." : `${failing.length} servers can't connect.`,
      tone: "warn",
      detail: "The reason is under Details.",
      action: "Review",
      reveal: mcpDetailsId(failing[0].name),
    };
  }
  if (on.length === 0) {
    return { kind: "off", status: servers.length === 1 ? "1 server, off." : `${servers.length} servers, all off.`, tone: "off", ...addServer };
  }
  const connected = on.filter((server) => server.status === "connected").length;
  return { kind: "on", status: `${plural(servers.length, "server")}, ${connected} connected.`, tone: connected > 0 ? "good" : "off", ...addServer };
}

// ----------------------------------------------------------------- Reads

interface Read<T> {
  value: T;
  loaded: boolean;
  failed: boolean;
}

/** One list read: keeps the last list on a failed read, and says that it failed. */
function useListRead<T>(path: string, key: "skills" | "drafts" | "items" | "servers") {
  const [read, setRead] = useState<Read<T[]>>({ value: [], loaded: false, failed: false });
  const refresh = useCallback(async () => {
    try {
      const response = await apiFetch(`${API_URL}${path}`);
      if (!response.ok) {
        setRead((current) => ({ ...current, failed: true }));
        return;
      }
      const payload = (await response.json()) as Record<string, unknown> | null;
      const list = payload?.[key];
      setRead({ value: Array.isArray(list) ? (list as T[]) : [], loaded: true, failed: false });
    } catch {
      setRead((current) => ({ ...current, failed: true }));
    }
  }, [path, key]);
  return [read, refresh] as const;
}

const refreshToolRegistry = () => { void useChatStore.getState().fetchToolRegistry(); };

/** A message the backend sent, when it is plain text, structured detail, or FastAPI validation array. */
const detailText = (payload: unknown): string | null => {
  const detail = (payload as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string" && detail.trim()) return detail.trim();
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => (item && typeof item === "object" ? (item as { msg?: unknown }).msg : null))
      .filter((msg): msg is string => typeof msg === "string" && Boolean(msg.trim()));
    if (messages.length > 0) return messages.join("; ");
  }
  if (detail && typeof detail === "object") {
    const record = detail as { message?: unknown; code?: unknown; type?: unknown };
    if (typeof record.message === "string" && record.message.trim()) return record.message.trim();
    if (typeof record.code === "string" && record.code.trim()) return record.code.trim();
    if (typeof record.type === "string" && record.type.trim()) return record.type.trim();
  }
  return null;
};

const MAX_SKILL_IMPORT_BYTES = 64 * 1024;

export function ExtensionsTab() {
  const [skills, fetchSkills] = useListRead<SkillInfo>("/api/skills", "skills");
  const [drafts, fetchDrafts] = useListRead<SkillDraftInfo>("/api/skills/drafts?status=pending_review", "drafts");
  const [catalog, fetchCatalog] = useListRead<CatalogItem>("/api/catalog", "items");
  const [servers, fetchServers] = useListRead<McpServer>("/api/mcp/servers", "servers");

  useEffect(() => {
    void fetchSkills();
    void fetchDrafts();
    void fetchCatalog();
    void fetchServers();
  }, [fetchSkills, fetchDrafts, fetchCatalog, fetchServers]);

  // Poll MCP servers only while the Extensions tab (which holds MCP) is shown.
  useEffect(() => {
    const id = setInterval(() => void fetchServers(), 5000);
    return () => clearInterval(id);
  }, [fetchServers]);

  return (
    <>
      <SettingsGroup anchor="skills">
        <SkillsCardView
          read={skills}
          refresh={fetchSkills}
          drafts={drafts}
          refreshDrafts={fetchDrafts}
        />
      </SettingsGroup>
      <SettingsGroup anchor="discover">
        <FindMoreCardView read={catalog} refresh={fetchCatalog} afterInstall={() => { void fetchSkills(); void fetchServers(); }} />
      </SettingsGroup>
      <SettingsGroup anchor="mcp">
        <McpCardView read={servers} refresh={fetchServers} />
      </SettingsGroup>
    </>
  );
}

// ----------------------------------------------------------------- Skills

function SkillsCardView({
  read,
  refresh,
  drafts,
  refreshDrafts,
}: {
  read: Read<SkillInfo[]>;
  refresh: () => Promise<void>;
  drafts: Read<SkillDraftInfo[]>;
  refreshDrafts: () => Promise<void>;
}) {
  const details = useCardDetails();
  const [message, setMessage] = useState<string | null>(null);
  const [actionFailed, setActionFailed] = useState(false);
  const [importContent, setImportContent] = useState("");
  const [importFileName, setImportFileName] = useState("");
  const [importing, setImporting] = useState(false);
  const [importStatus, setImportStatus] = useState<{ text: string; isError: boolean } | null>(null);
  const [busyDraftId, setBusyDraftId] = useState<string | null>(null);
  const [draftStatus, setDraftStatus] = useState<{ text: string; isError: boolean } | null>(null);

  const handleToggle = async (name: string, enabled: boolean) => {
    setActionFailed(false);
    setMessage(null);
    try {
      const response = await apiFetch(`${API_URL}/api/skills/${name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (!response.ok) {
        setActionFailed(true);
        setMessage(`Couldn't turn ${name} ${enabled ? "on" : "off"}.`);
      }
      void refresh();
    } catch {
      setActionFailed(true);
      setMessage(`Couldn't turn ${name} ${enabled ? "on" : "off"}.`);
    }
  };

  const handleReload = async () => {
    setActionFailed(false);
    setMessage(null);
    try {
      const response = await apiFetch(`${API_URL}/api/skills/reload`, { method: "POST" });
      if (!response.ok) {
        setActionFailed(true);
        setMessage("Couldn't reload the skills.");
      }
      void refresh();
      void refreshDrafts();
    } catch {
      setActionFailed(true);
      setMessage("Couldn't reload the skills.");
    }
  };

  const handleFileChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;
    if (file.size > MAX_SKILL_IMPORT_BYTES) {
      setImportContent("");
      setImportFileName("");
      event.target.value = "";
      setImportStatus({ text: "Skill file exceeds 64 KiB limit.", isError: true });
      return;
    }
    try {
      const text = await file.text();
      setImportContent(text);
      setImportFileName(file.name);
      setImportStatus(null);
    } catch {
      setImportContent("");
      setImportFileName("");
      setImportStatus({ text: "Couldn't read the selected file.", isError: true });
    }
  };

  const handleImport = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!importContent.trim()) {
      setImportStatus({ text: "Paste SKILL.md content or choose a .md file.", isError: true });
      return;
    }
    setImporting(true);
    setImportStatus(null);
    setDraftStatus(null);
    try {
      const payload: { content: string; file_name?: string } = { content: importContent };
      if (importFileName.trim()) {
        payload.file_name = importFileName.trim();
      }
      const response = await apiFetch(`${API_URL}/api/skills/import`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        setImportStatus({
          text: detailText(data) ?? `Import failed (${response.status}).`,
          isError: true,
        });
      } else {
        setImportContent("");
        setImportFileName("");
        setImportStatus({ text: "Staged for review (not active yet).", isError: false });
        void refreshDrafts();
      }
    } catch {
      setImportStatus({ text: "Couldn't import the skill draft.", isError: true });
    } finally {
      setImporting(false);
    }
  };

  const handleApproveDraft = async (draft: SkillDraftInfo) => {
    setBusyDraftId(draft.draft_id);
    setDraftStatus(null);
    try {
      const response = await apiFetch(`${API_URL}/api/skills/drafts/${encodeURIComponent(draft.draft_id)}/activate`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_revision: draft.revision,
          expected_digest: draft.draft_digest,
        }),
      });
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        const fallback = response.status === 409
          ? `Approval or conflict prevented activating ${draft.skill_name} (409).`
          : `Couldn't activate ${draft.skill_name}.`;
        setDraftStatus({ text: detailText(data) ?? fallback, isError: true });
        if (response.status === 409) {
          void refreshDrafts();
        }
      } else {
        setDraftStatus({ text: `Activated ${draft.skill_name}.`, isError: false });
        void refresh();
        void refreshDrafts();
      }
    } catch {
      setDraftStatus({ text: `Couldn't activate ${draft.skill_name}.`, isError: true });
    } finally {
      setBusyDraftId(null);
    }
  };

  const handleRejectDraft = async (draft: SkillDraftInfo) => {
    setBusyDraftId(draft.draft_id);
    setDraftStatus(null);
    try {
      const response = await apiFetch(`${API_URL}/api/skills/drafts/${encodeURIComponent(draft.draft_id)}/reject`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expected_revision: draft.revision }),
      });
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        const fallback = response.status === 409
          ? `Draft conflict while rejecting ${draft.skill_name} (409).`
          : `Couldn't reject ${draft.skill_name}.`;
        setDraftStatus({ text: detailText(data) ?? fallback, isError: true });
        if (response.status === 409) {
          void refreshDrafts();
        }
      } else {
        setDraftStatus({ text: `Rejected ${draft.skill_name}.`, isError: false });
        void refreshDrafts();
      }
    } catch {
      setDraftStatus({ text: `Couldn't reject ${draft.skill_name}.`, isError: true });
    } finally {
      setBusyDraftId(null);
    }
  };

  const card = skillsCard(read.value, read.loaded, read.failed, actionFailed);
  const list = read.value;
  const pendingDrafts = drafts.value;
  const body = read.loaded && list.length > 0 ? (
    <div className="border border-retro-text/10 rounded">
      {list.map((skill) => (
        <div key={skill.name} className="flex items-center gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
          <div className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${skill.enabled ? "bg-green-400" : "bg-retro-text/30"}`} />
          <div className="flex-1 min-w-0">
            <div className="text-[10px] font-bold text-retro-text truncate">
              {skill.name}
              {skill.user_invocable && <span className="text-retro-highlight/60 ml-1 font-normal">invocable</span>}
            </div>
            <div className="text-[9px] text-retro-text/40 truncate">{skill.description}</div>
          </div>
          <button
            onClick={() => void handleToggle(skill.name, !skill.enabled)}
            role="switch"
            aria-checked={skill.enabled}
            aria-label={skill.name}
            className={`text-[9px] px-0.5 ${skill.enabled ? "text-green-400 hover:text-red-400" : "text-retro-text/40 hover:text-green-400"}`}
          >
            {skill.enabled ? "on" : "off"}
          </button>
        </div>
      ))}
    </div>
  ) : null;

  return (
    <AccountCard
      label="Skills"
      status={card.status}
      tone={card.tone}
      detail={card.detail}
      action={cardButton(card, details, () => { void refresh(); void refreshDrafts(); })}
      details={details}
      body={body}
    >
      <div className="px-1 flex flex-col gap-2">
        <div className="flex flex-col gap-1">
          {list.map((skill) => (
            <div key={skill.name} id={skillDetailsId(skill.name)} tabIndex={-1} className="text-[9px] text-retro-text/60">
              <span className="font-bold text-retro-text/80">{skill.name}</span>
              {" · needs: "}
              {skill.requires_tools.length > 0 ? skill.requires_tools.join(", ") : "no tools"}
            </div>
          ))}
        </div>

        <form onSubmit={(event) => void handleImport(event)} className="border border-retro-text/15 rounded p-1.5 flex flex-col gap-1">
          <div className="text-[9px] font-bold uppercase tracking-wider text-retro-text/70">Import SKILL.md</div>
          <input
            type="text"
            aria-label="Skill file name"
            placeholder="optional-file-name.md"
            value={importFileName}
            onChange={(event) => setImportFileName(event.target.value)}
            className="text-[9px] bg-black/20 border border-retro-text/20 rounded px-1 py-0.5 text-retro-text"
          />
          <input
            type="file"
            accept=".md"
            aria-label="Upload SKILL.md file"
            onChange={(event) => void handleFileChange(event)}
            className="text-[9px] text-retro-text/60"
          />
          <textarea
            aria-label="SKILL.md content"
            placeholder="---\nname: My Skill\ndescription: What it does\n---\n\nInstructions..."
            value={importContent}
            onChange={(event) => setImportContent(event.target.value)}
            rows={4}
            className="text-[9px] font-mono bg-black/20 border border-retro-text/20 rounded px-1 py-0.5 text-retro-text"
          />
          <div className="flex items-center gap-2">
            <button
              type="submit"
              disabled={importing}
              className={settingsActionClass}
            >
              {importing ? "Importing..." : "Import draft"}
            </button>
            {importStatus && (
              <span role={importStatus.isError ? "alert" : "status"} className={`text-[9px] ${importStatus.isError ? "text-red-300" : "text-green-400"}`}>
                {importStatus.text}
              </span>
            )}
          </div>
        </form>

        {(pendingDrafts.length > 0 || draftStatus || drafts.failed) && (
          <div className="border border-retro-text/15 rounded p-1.5 flex flex-col gap-1.5">
            <div className="text-[9px] font-bold uppercase tracking-wider text-retro-text/70">
              Pending review drafts ({pendingDrafts.length})
            </div>
            {drafts.failed && (
              <div role="alert" className="text-[9px] text-amber-300">
                Couldn't load pending review drafts.
              </div>
            )}
            {draftStatus && (
              <div role={draftStatus.isError ? "alert" : "status"} className={`text-[9px] ${draftStatus.isError ? "text-red-300" : "text-green-400"}`}>
                {draftStatus.text}
              </div>
            )}
            {pendingDrafts.map((draft) => {
              const isBusy = busyDraftId === draft.draft_id;
              return (
                <div key={draft.draft_id} className="border border-retro-text/10 rounded p-1 flex flex-col gap-1">
                  <div className="flex items-center justify-between gap-1 text-[9px]">
                    <span className="font-bold text-retro-text">{draft.skill_name}</span>
                    <span className="text-retro-text/40">{draft.source_kind ?? "trace"}</span>
                  </div>
                  <div className="text-[8px] font-mono text-retro-text/60 break-all">
                    SHA-256: {draft.draft_digest}
                  </div>
                  <div className="text-[9px] text-retro-text/60">
                    Tools: {draft.requires_tools.length > 0 ? draft.requires_tools.join(", ") : "none"}
                    {" · Permissions: "}
                    {draft.declared_permissions.length > 0 ? draft.declared_permissions.join(", ") : "none"}
                  </div>
                  {draft.elevated_permissions.length > 0 && (
                    <div className="text-[9px] text-amber-300">
                      Elevated: {draft.elevated_permissions.join(", ")}
                    </div>
                  )}
                  {draft.unified_diff && (
                    <pre className="text-[8px] font-mono bg-black/30 border border-retro-text/10 rounded p-1 overflow-x-auto whitespace-pre-wrap text-retro-text/70">
                      {draft.unified_diff}
                    </pre>
                  )}
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => void handleApproveDraft(draft)}
                      className="text-[9px] text-green-400 hover:text-green-300 disabled:text-retro-text/30 uppercase tracking-wider"
                    >
                      Approve &amp; Activate
                    </button>
                    <button
                      type="button"
                      disabled={isBusy}
                      onClick={() => void handleRejectDraft(draft)}
                      className="text-[9px] text-red-400 hover:text-red-300 disabled:text-retro-text/30 uppercase tracking-wider"
                    >
                      Reject
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}

        {message && <div className="text-[9px] text-retro-highlight">{message}</div>}
        <div>
          <button
            onClick={() => void handleReload()}
            className="text-[9px] text-retro-text/40 hover:text-retro-highlight py-0.5 uppercase tracking-wider"
          >
            Reload skills
          </button>
        </div>
      </div>
    </AccountCard>
  );
}

// -------------------------------------------------------------- Find more

function FindMoreCardView({ read, refresh, afterInstall }: {
  read: Read<CatalogItem[]>;
  refresh: () => Promise<void>;
  afterInstall: () => void;
}) {
  const details = useCardDetails();
  const [installing, setInstalling] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [actionFailed, setActionFailed] = useState(false);

  const handleInstall = async (item: CatalogItem) => {
    const identifier = itemKey(item);
    setInstalling(identifier);
    setActionFailed(false);
    setMessage(null);
    try {
      const response = await apiFetch(`${API_URL}/api/catalog/install/${encodeURIComponent(identifier)}`, { method: "POST" });
      if (response.ok) {
        void refresh();
        afterInstall();
      } else {
        setActionFailed(true);
        setMessage(`Couldn't install ${item.name}.`);
      }
    } catch {
      setActionFailed(true);
      setMessage(`Couldn't install ${item.name}.`);
    }
    setInstalling(null);
  };

  const card = findMoreCard(read.value, read.loaded, read.failed, actionFailed);
  const items = read.value;
  const body = read.loaded && items.length > 0 ? (
    <div className="border border-retro-text/10 rounded">
      {items.map((item) => {
        const key = itemKey(item);
        const installLabel = item.installed && item.update_available ? "update" : "install";
        return (
          <div key={item.catalog_id ?? `${item.type}:${item.name}`} className="flex items-center gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
            <div className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${item.installed ? "bg-green-400" : "bg-retro-text/30"}`} />
            <div className="flex-1 min-w-0">
              <div className="text-[10px] font-bold text-retro-text truncate">{item.name}</div>
              <div className="text-[9px] text-retro-text/40 truncate">{item.description}</div>
            </div>
            {item.installed && !item.update_available ? (
              <span className="text-[9px] text-green-400/60 px-0.5">installed</span>
            ) : !installable(item) ? (
              <span className="text-[9px] text-red-400/60 px-0.5">can't install</span>
            ) : (
              <button
                onClick={() => void handleInstall(item)}
                disabled={installing === key}
                aria-label={`${installLabel} for ${item.name}`}
                className="text-[9px] text-retro-highlight hover:text-retro-text px-0.5 disabled:text-retro-text/20"
              >
                {installing === key ? "..." : installLabel}
              </button>
            )}
          </div>
        );
      })}
    </div>
  ) : null;

  return (
    <AccountCard
      label="Find more"
      status={card.status}
      tone={card.tone}
      detail={card.detail}
      action={cardButton(card, details, () => void refresh())}
      details={details}
      body={body}
    >
      <div className="px-1 flex flex-col gap-1">
        {items.map((item) => {
          const kind = item.type === "skill" ? "skill" : item.type === "mcp_server" ? "MCP server" : "extension pack";
          return (
            <div key={item.catalog_id ?? `${item.type}:${item.name}`} id={findMoreDetailsId(itemKey(item))} tabIndex={-1} className="text-[9px] text-retro-text/60">
              <span className="font-bold text-retro-text/80">{item.name}</span>
              {` · ${kind}`}
              {" · needs: "}
              {item.requires_tools.length > 0 ? item.requires_tools.join(", ") : "no tools"}
              {item.type === "extension_pack" && item.contribution_types?.length ? ` · adds: ${item.contribution_types.join(", ")}` : null}
              {!item.installed && !installable(item) && (
                <div className="text-amber-300/70">{`Can't be installed: ${catalogStatusWords(item.status)}.`}</div>
              )}
            </div>
          );
        })}
        {message && <div className="text-[9px] text-retro-highlight">{message}</div>}
      </div>
    </AccountCard>
  );
}

// ------------------------------------------------------------ MCP servers

function serverDot(server: McpServer): string {
  if (!server.enabled) return "bg-retro-text/30";
  if (server.status === "connected") return "bg-green-400";
  if (server.status === "auth_required") return "bg-yellow-400 animate-pulse";
  if (server.status === "error") return "bg-red-400";
  return "bg-retro-text/30";
}

function serverLine(server: McpServer): string | null {
  if (!server.enabled) return null;
  if (server.status === "connected") return plural(server.tool_count, "tool");
  if (server.status === "auth_required") return "needs a token";
  if (server.status === "error") return "can't connect";
  return null;
}

function McpCardView({ read, refresh }: { read: Read<McpServer[]>; refresh: () => Promise<void> }) {
  const details = useCardDetails();
  // A test's answer, shown for a few seconds; it never marks the card, since
  // the row and the card's "can't connect" line already say when a server fails.
  const [testResult, setTestResult] = useState<string | null>(null);
  // Why the latest switch or remove did not go through. It stays until the next one.
  const [message, setMessage] = useState<string | null>(null);
  const [configuring, setConfiguring] = useState<string | null>(null);
  const [actionFailed, setActionFailed] = useState(false);
  const testTimer = useRef<number | null>(null);
  // A test can answer after the tab has closed; then no timer may start.
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      if (testTimer.current !== null) window.clearTimeout(testTimer.current);
      testTimer.current = null;
    };
  }, []);

  const afterChange = () => {
    void refresh();
    refreshToolRegistry();
  };

  const handleToggle = async (name: string, enabled: boolean) => {
    setActionFailed(false);
    setMessage(null);
    try {
      const response = await apiFetch(`${API_URL}/api/mcp/servers/${name}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (!response.ok) {
        setActionFailed(true);
        setMessage(`Couldn't turn ${name} ${enabled ? "on" : "off"}.`);
      }
      afterChange();
    } catch {
      setActionFailed(true);
      setMessage(`Couldn't turn ${name} ${enabled ? "on" : "off"}.`);
    }
  };

  const handleRemove = async (name: string) => {
    setActionFailed(false);
    setMessage(null);
    try {
      const response = await apiFetch(`${API_URL}/api/mcp/servers/${name}`, { method: "DELETE" });
      if (!response.ok) {
        setActionFailed(true);
        setMessage(`Couldn't remove ${name}.`);
      }
      afterChange();
    } catch {
      setActionFailed(true);
      setMessage(`Couldn't remove ${name}.`);
    }
  };

  const handleTest = async (name: string) => {
    if (testTimer.current !== null) window.clearTimeout(testTimer.current);
    testTimer.current = null;
    setTestResult(`Testing ${name}...`);
    let result: string;
    try {
      const response = await apiFetch(`${API_URL}/api/mcp/servers/${name}/test`, { method: "POST" });
      const payload = await response.json();
      result = response.ok
        ? `${name}: OK — ${payload.tool_count} tools`
        : `${name}: ${detailText(payload) ?? "the test failed"}`;
    } catch {
      result = `${name}: connection failed`;
    }
    if (!mounted.current) return;
    setTestResult(result);
    if (testTimer.current !== null) window.clearTimeout(testTimer.current);
    testTimer.current = window.setTimeout(() => { testTimer.current = null; setTestResult(null); }, 5000);
  };

  const card = mcpCard(read.value, read.loaded, read.failed, actionFailed);
  const list = read.value;
  const body = read.loaded && list.length > 0 ? (
    <div className="border border-retro-text/10 rounded">
      {list.map((server) => {
        const line = serverLine(server);
        return (
          <div key={server.name} className="flex items-center gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
            <div className={`w-1.5 h-1.5 rounded-full flex-shrink-0 ${serverDot(server)}`} />
            <div className="flex-1 min-w-0">
              <div className="text-[10px] font-bold text-retro-text truncate">{server.name}</div>
              {(server.description || line) && (
                <div className="text-[9px] text-retro-text/40 truncate">
                  {[server.description, line].filter(Boolean).join(" · ")}
                </div>
              )}
            </div>
            <button
              onClick={() => void handleToggle(server.name, !server.enabled)}
              role="switch"
              aria-checked={server.enabled}
              aria-label={server.name}
              className={`text-[9px] px-0.5 ${!server.enabled ? "text-retro-text/40 hover:text-green-400" : server.status === "connected" ? "text-green-400 hover:text-red-400" : server.status === "auth_required" ? "text-yellow-400 hover:text-red-400" : server.status === "error" ? "text-red-400 hover:text-red-400" : "text-retro-text/40 hover:text-red-400"}`}
            >
              {server.enabled ? "on" : "off"}
            </button>
          </div>
        );
      })}
    </div>
  ) : null;

  return (
    <AccountCard
      label="MCP servers"
      status={card.status}
      tone={card.tone}
      detail={card.detail}
      action={cardButton(card, details, () => void refresh())}
      details={details}
      body={body}
    >
      <div className="px-1 flex flex-col gap-2">
        {list.length > 0 && (
          <div className="border border-retro-text/10 rounded">
            {list.map((server) => (
              <div key={server.name}>
                <div id={mcpDetailsId(server.name)} tabIndex={-1} className="flex items-start gap-1 px-1 py-0.5 border-b border-retro-text/10 last:border-b-0">
                  <div className="flex-1 min-w-0 text-[9px] text-retro-text/60">
                    <div className="font-bold text-retro-text/80">{server.name}</div>
                    <div className="break-all">{server.url}</div>
                    {server.enabled && server.status === "error" && (
                      <div className="text-amber-300/70">{server.status_message || "It can't connect."}</div>
                    )}
                  </div>
                  {(server.status === "auth_required" || server.has_headers) && (
                    <button
                      id={mcpSetupId(server.name)}
                      onClick={() => setConfiguring(server.name)}
                      className="text-[9px] text-yellow-400 hover:text-retro-highlight px-0.5"
                      title="Set the server's token"
                      aria-label={`${server.status === "auth_required" ? "setup" : "key"} for ${server.name}`}
                    >
                      {server.status === "auth_required" ? "setup" : "key"}
                    </button>
                  )}
                  <button
                    onClick={() => void handleTest(server.name)}
                    className="text-[9px] text-retro-text/40 hover:text-retro-highlight px-0.5"
                    title="Test connection"
                    aria-label={`test for ${server.name}`}
                  >
                    test
                  </button>
                  <button
                    onClick={() => void handleRemove(server.name)}
                    className="text-[9px] text-retro-text/30 hover:text-red-400 px-0.5"
                    title="Remove server"
                    aria-label={`remove for ${server.name}`}
                  >
                    remove
                  </button>
                </div>
                {configuring === server.name && (
                  <TokenConfigForm server={server} onClose={() => setConfiguring(null)} onSaved={afterChange} />
                )}
              </div>
            ))}
          </div>
        )}
        {message && <div className="text-[9px] text-retro-highlight px-1">{message}</div>}
        {testResult && <div className="text-[9px] text-retro-highlight px-1">{testResult}</div>}
        <AddServerForm
          onAdd={() => { setActionFailed(false); setMessage(null); afterChange(); }}
          onFailed={() => setActionFailed(true)}
        />
      </div>
    </AccountCard>
  );
}

function TokenConfigForm({
  server,
  onClose,
  onSaved,
}: {
  server: McpServer;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [token, setToken] = useState("");
  const [status, setStatus] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const handleSaveAndTest = async () => {
    if (!token.trim()) return;
    setSaving(true);
    setStatus("Saving...");
    try {
      const saveRes = await apiFetch(`${API_URL}/api/mcp/servers/${server.name}/token`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: token.trim() }),
      });
      if (!saveRes.ok) {
        const data = await saveRes.json();
        setStatus(detailText(data) ?? "Failed to save token");
        setSaving(false);
        return;
      }
      setStatus("Testing...");
      const testRes = await apiFetch(`${API_URL}/api/mcp/servers/${server.name}/test`, { method: "POST" });
      const testData = await testRes.json();
      if (testData.status === "ok") {
        setStatus(`Connected — ${testData.tool_count} tools`);
        setTimeout(() => { onClose(); onSaved(); }, 1500);
      } else {
        setStatus(testData.message || detailText(testData) || "Connection failed");
      }
    } catch {
      setStatus("Connection failed");
    }
    setSaving(false);
  };

  return (
    <div className="px-1 py-1 border border-retro-text/10 rounded space-y-1 mx-1 mb-1 bg-retro-bg/50">
      {server.auth_hint && (
        <div className="text-[9px] text-retro-highlight/70">
          {server.auth_hint.split(/(https?:\/\/[^\s)]+)/).map((part, i) =>
            part.match(/^https?:\/\//) ? (
              <a key={i} href={part} target="_blank" rel="noopener noreferrer" className="underline hover:text-retro-text">{part}</a>
            ) : (
              <span key={i}>{part}</span>
            )
          )}
        </div>
      )}
      <input
        type="password"
        placeholder="Paste token here"
        value={token}
        onChange={(e) => setToken(e.target.value)}
        className="w-full bg-transparent text-[9px] text-retro-text border-b border-retro-text/20 px-0.5 py-0.5 outline-none focus:border-retro-highlight"
      />
      {status && (
        <div className={`text-[9px] ${status.startsWith("Connected") ? "text-green-400" : "text-retro-highlight"}`}>
          {status}
        </div>
      )}
      <div className="flex gap-1">
        <button
          onClick={handleSaveAndTest}
          disabled={saving || !token.trim()}
          className="text-[9px] text-retro-highlight hover:text-retro-text uppercase tracking-wider disabled:text-retro-text/20"
        >
          Save & Test
        </button>
        <button
          onClick={onClose}
          className="text-[9px] text-retro-text/40 hover:text-retro-text uppercase tracking-wider"
        >
          Cancel
        </button>
      </div>
    </div>
  );
}

/**
 * The add-server form, always shown under Details. The card's "Add server"
 * button only opens Details here; "Save server" is what adds it.
 *
 * #1309 S6: it adds through the Accounts card's install route, like the
 * Accounts form: the server starts off with no tool allowed, and a token goes
 * to the vault through the existing token route. No cockpit path adds a server
 * that starts with every tool.
 */
function AddServerForm({ onAdd, onFailed }: { onAdd: () => void; onFailed: () => void }) {
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [description, setDescription] = useState("");
  const [authToken, setAuthToken] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const handleSubmit = async () => {
    if (!name.trim() || !url.trim()) {
      setError("A name and a URL are both needed.");
      return;
    }
    setSaving(true);
    let added = false;
    try {
      await connectorsApi.installMcp(name.trim(), url.trim(), description.trim());
      added = true;
      if (authToken.trim()) await connectorsApi.setMcpToken(name.trim(), authToken.trim());
      setName("");
      setUrl("");
      setDescription("");
      setAuthToken("");
      setError("");
      onAdd();
    } catch (failure) {
      setError(added ? "Added, but Seraph couldn't save its token. Set the token on the server again." : mcpInstallFailure(failure));
      if (added) onAdd(); else onFailed();
    } finally {
      setSaving(false);
    }
  };

  const field = "w-full bg-transparent text-[9px] text-retro-text border-b border-retro-text/20 px-0.5 py-0.5 outline-none focus:border-retro-highlight";
  return (
    <div className="px-1 py-1 border border-retro-text/10 rounded space-y-1" role="group" aria-label="New MCP server">
      <div className="text-[9px] uppercase tracking-wider text-retro-text/60">New MCP server</div>
      <input id={ADD_SERVER_FIELD_ID} type="text" aria-label="Server name" placeholder="Server name" value={name} onChange={(e) => setName(e.target.value)} className={field} />
      <input type="text" aria-label="Server URL" placeholder="URL (e.g. http://host.docker.internal:9100/mcp)" value={url} onChange={(e) => setUrl(e.target.value)} className={field} />
      <input type="text" aria-label="Server description" placeholder="Description (optional)" value={description} onChange={(e) => setDescription(e.target.value)} className={field} />
      <input type="password" aria-label="Server token" placeholder="Auth token (optional)" value={authToken} onChange={(e) => setAuthToken(e.target.value)} className={field} />
      <div className="text-[9px] text-retro-text/60">A new server starts off with no tools allowed. Turn it on and choose its tools on its card in Settings → Accounts.</div>
      {error && <div className="text-[9px] text-red-400">{error}</div>}
      <button type="button" onClick={() => void handleSubmit()} disabled={saving} className={settingsActionClass}>
        Save server
      </button>
    </div>
  );
}

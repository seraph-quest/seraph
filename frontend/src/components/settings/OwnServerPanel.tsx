import { useEffect, useRef, useState } from "react";
import {
  formatTokenLimit,
  isConfigurationUnreadable,
  OWN_SERVER_LIMITS,
  OWN_SERVER_REASONING_EFFORTS,
  OWN_SERVER_SLOTS,
  OWN_SERVER_TEST_MAX_SECONDS,
  ownServerCodeText,
  ownServerErrorCode,
  ownServerSavePayload,
  parseTokenLimit,
} from "../../lib/modelFabric";
import type {
  ModelFabricSettingsStatus,
  OwnServerCheckResult,
  OwnServerModelMetadata,
  OwnServerProviderChoice,
  OwnServerReasoningEffort,
  OwnServerSlotFields,
  OwnServerSlotName,
} from "../../lib/modelFabric";
import {
  CLIENT_STOPPED_WAITING,
  OwnServerRequestError,
  postOwnServerCheck,
  postOwnServerTest,
} from "../../lib/ownServerActions";
import type { ChatRouteReadiness } from "./ModelCard";
import { OwnServerEmbeddingIndex } from "./OwnServerEmbeddingIndex";
import { SettingsRow, settingsActionClass, settingsLinkClass } from "./settingsLayout";
import type { SettingsTone } from "./settingsLayout";

export const OWN_SERVER_PANEL_ID = "settings-own-server";

export function scrollToOwnServerPanel(): void {
  document.getElementById(OWN_SERVER_PANEL_ID)?.scrollIntoView?.({ block: "start" });
}

export const OWN_SERVER_EMBEDDING_TEST_CODES: ReadonlySet<string> = new Set(["own_server_embedding_test_required"]);
export const OWN_SERVER_TIMEOUT_NOTE =
  "Up to 600 seconds. While a slow model loads, it holds Seraph's one shared inference slot, so every other request, NEAR chat included, waits behind it.";
export const OWN_SERVER_ADDRESS_NOTE =
  "Use a server on this computer, your local network, or Tailscale.";

const inputClass =
  "min-w-0 rounded border border-retro-text/20 bg-retro-bg px-2 py-1 text-[11px] text-retro-text disabled:opacity-40";

type ModelDraft = {
  contextWindow: string;
  maxOutputTokens: string;
  timeoutSeconds: string;
  temperature: string;
  maxBatchSize: string;
  textReasoning: "" | OwnServerReasoningEffort;
  visionReasoning: OwnServerReasoningEffort;
};

type SlotOwners = Record<OwnServerSlotName, string | null>;

type InitialState = {
  mode: OwnServerProviderChoice;
  baseUrl: string;
  owners: SlotOwners;
  drafts: Record<string, ModelDraft>;
  expanded: string | null;
};

const DEFAULT_DRAFT: ModelDraft = {
  contextWindow: "128K",
  maxOutputTokens: "8K",
  timeoutSeconds: String(OWN_SERVER_LIMITS.defaultTimeoutSeconds),
  temperature: "",
  maxBatchSize: String(OWN_SERVER_LIMITS.defaultBatchSize),
  textReasoning: "",
  visionReasoning: "none",
};

function defaultDraft(meta?: OwnServerModelMetadata): ModelDraft {
  return {
    ...DEFAULT_DRAFT,
    ...(meta?.context_length ? { contextWindow: formatTokenLimit(meta.context_length) } : {}),
    ...(meta?.max_completion_tokens ? { maxOutputTokens: formatTokenLimit(meta.max_completion_tokens) } : {}),
  };
}

function hostOf(url: string): string | null {
  try {
    return new URL(url).hostname.replace(/^\[|\]$/g, "") || null;
  } catch {
    return null;
  }
}

function intField(value: string, min: number, max: number): number | null {
  if (!/^\d+$/.test(value.trim())) return null;
  const num = Number(value.trim());
  return Number.isSafeInteger(num) && num >= min && num <= max ? num : null;
}

function timeoutField(value: string): number | null {
  if (!/^\d+(\.\d+)?$/.test(value.trim())) return null;
  const num = Number(value.trim());
  return num >= OWN_SERVER_LIMITS.minTimeoutSeconds && num <= OWN_SERVER_LIMITS.maxTimeoutSeconds ? num : null;
}

function temperatureField(value: string): number | null | undefined {
  if (value.trim() === "") return null;
  if (!/^\d+(\.\d+)?$/.test(value.trim())) return undefined;
  const num = Number(value.trim());
  return num <= OWN_SERVER_LIMITS.maxTemperature ? num : undefined;
}

export function ownServerFailureText(reason: unknown, host: string | null): string {
  if (reason instanceof OwnServerRequestError) {
    if (reason.code === CLIENT_STOPPED_WAITING) return "Seraph stopped waiting; the server may still be working.";
    if (reason.status === null) return "Seraph's backend did not answer. Nothing was changed; try again.";
    if (reason.code && OWN_SERVER_WORDED_OR_CUSTOM(reason.code)) return ownServerCodeText(reason.code, host);
    return reason.serverMessage ?? ownServerCodeText(reason.code, host);
  }
  const message = reason instanceof Error ? reason.message : String(reason ?? "");
  const code = ownServerErrorCode(message);
  return code ? ownServerCodeText(code, host) : `That did not finish: ${message.slice(0, 300) || "unknown error"}.`;
}

function OWN_SERVER_WORDED_OR_CUSTOM(code: string): boolean {
  return code.startsWith("own_server_") || code.startsWith("provider_");
}

function buildInitialState(settings: ModelFabricSettingsStatus | null): InitialState {
  const own = settings?.own_server;
  const providers = own?.slot_providers;
  const anyOwn = Boolean(
    providers && (providers.text === "own_server" || providers.vision === "own_server" || providers.embedding === "own_server"),
  );
  const mode: OwnServerProviderChoice = anyOwn ? "own_server" : "near_tee";
  const baseUrl = own?.base_url ?? "";

  const owners: SlotOwners = { text: null, vision: null, embedding: null };
  const drafts: Record<string, ModelDraft> = {};
  const metaMap = own?.endpoint?.model_metadata ?? {};
  const activeModelsWithDraft = new Set<string>();

  for (const modelId of own?.endpoint?.models ?? []) {
    drafts[modelId] = defaultDraft(metaMap[modelId]);
  }

  // First hydrate from active owners so disabled stale slots never overwrite active config.
  for (const pass of ["active", "inactive"] as const) {
    for (const slotName of OWN_SERVER_SLOTS) {
      const slot = own?.slots[slotName];
      if (!slot) continue;
      const isActiveOwner = Boolean(providers?.[slotName] === "own_server" && slot.enabled);
      if ((pass === "active") !== isActiveOwner) continue;
      if (!drafts[slot.model_id]) {
        drafts[slot.model_id] = defaultDraft(metaMap[slot.model_id]);
      }
      if (isActiveOwner) {
        owners[slotName] = slot.model_id;
      } else if (activeModelsWithDraft.has(slot.model_id)) {
        continue;
      }
      const existing = drafts[slot.model_id];
      if (slotName !== "embedding") {
        existing.contextWindow = formatTokenLimit(slot.max_input_tokens);
        existing.maxOutputTokens = formatTokenLimit(slot.max_output_tokens);
        existing.timeoutSeconds = String(slot.timeout_seconds);
        existing.temperature = slot.temperature != null ? String(slot.temperature) : "";
        activeModelsWithDraft.add(slot.model_id);
      } else {
        if (owners.text !== slot.model_id && owners.vision !== slot.model_id) {
          existing.contextWindow = formatTokenLimit(slot.max_input_tokens);
          existing.timeoutSeconds = String(slot.timeout_seconds);
        }
        if (slot.max_batch_size != null) {
          existing.maxBatchSize = String(slot.max_batch_size);
        }
      }
      if (slotName === "text") {
        existing.textReasoning = slot.reasoning_effort ?? "";
      }
      if (slotName === "vision") {
        existing.visionReasoning = slot.reasoning_effort ?? "none";
      }
      if (isActiveOwner) {
        activeModelsWithDraft.add(slot.model_id);
      }
    }
  }

  const expanded =
    owners.text ??
    owners.vision ??
    owners.embedding ??
    own?.endpoint?.models[0] ??
    Object.keys(drafts)[0] ??
    null;

  return {
    mode,
    baseUrl,
    owners,
    drafts,
    expanded,
  };
}

function summarizeStatus(settings: ModelFabricSettingsStatus | null): {
  tone: SettingsTone;
  status: string;
  detail?: string;
} {
  if (!settings) {
    return { tone: "off", status: "Loading model server settings…" };
  }
  if (settings.own_server_metadata_unavailable || isConfigurationUnreadable(settings.configuration_status)) {
    return {
      tone: "bad",
      status: "Seraph can't read its server settings.",
      detail: "Reload Settings before making changes.",
    };
  }
  const own = settings.own_server;
  if (!own) {
    return { tone: "good", status: "Using NEAR AI for all tasks." };
  }
  const active: string[] = [];
  for (const [slotName, label] of [
    ["text", "Text"],
    ["vision", "Screenshots"],
    ["embedding", "Memory"],
  ] as const) {
    if (own.slot_providers[slotName] === "own_server") {
      const slot = own.slots[slotName];
      active.push(slot?.model_id ? `${label}: ${slot.model_id}` : label);
    }
  }
  if (active.length === 0) {
    return { tone: "good", status: "Using NEAR AI for all tasks." };
  }
  const anyBlocked = OWN_SERVER_SLOTS.some(
    (name) => own.slot_providers[name] === "own_server" && own.slots[name]?.status === "blocked",
  );
  const host = own.host ?? hostOf(own.base_url ?? "") ?? "your server";
  return {
    tone: anyBlocked ? "warn" : "good",
    status: `Your own server at ${host} (${active.join(" · ")})`,
    detail: own.cost_label ?? "No charge — this is your own server.",
  };
}

export function OwnServerPanel({
  settings,
  stale,
  onSave,
  onSettings,
  onRefresh,
  screen,
  onScreenPatch,
}: {
  settings: ModelFabricSettingsStatus | null;
  stale: boolean;
  onSave: (payload: Record<string, unknown>) => Promise<ModelFabricSettingsStatus>;
  onSettings: (next: ModelFabricSettingsStatus) => void;
  onRefresh: () => Promise<void>;
  route?: ChatRouteReadiness | null;
  screen?: { analysis_enabled: boolean; provider: string } | null;
  onScreenPatch?: (patch: Record<string, unknown>) => Promise<boolean>;
}) {
  const initial = buildInitialState(settings);
  const [mode, setMode] = useState<OwnServerProviderChoice>(initial.mode);
  const [baseUrl, setBaseUrl] = useState(initial.baseUrl);
  const [owners, setOwners] = useState<SlotOwners>(initial.owners);
  const [drafts, setDrafts] = useState<Record<string, ModelDraft>>(initial.drafts);
  const [expanded, setExpanded] = useState<string | null>(initial.expanded);
  const [checkedRecord, setCheckedRecord] = useState<OwnServerCheckResult | null>(null);
  const [apiKey, setApiKey] = useState("");
  const [clearApiKey, setClearApiKey] = useState(false);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [runs, setRuns] = useState(0);
  const [editedLimits, setEditedLimits] = useState<Record<string, boolean>>({});
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const mounted = useRef(true);

  function runReindexAction(label: string, body: () => Promise<void>) {
    if (busy || stale) return;
    setBusy(label);
    setError(null);
    setNotice(null);
    void (async () => {
      try {
        await body();
        await onRefresh();
      } catch (reason) {
        if (mounted.current) {
          setError(ownServerFailureText(reason, hostOf(baseUrl.trim()) ?? settings?.own_server?.host ?? null));
        }
      } finally {
        if (mounted.current) {
          setRuns((n) => n + 1);
          setBusy(null);
        }
      }
    })();
  }

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    if (dirty || checkedRecord || !settings) return;
    const synced = buildInitialState(settings);
    setMode(synced.mode);
    setBaseUrl(synced.baseUrl);
    setOwners(synced.owners);
    setDrafts(synced.drafts);
    setExpanded(synced.expanded);
  }, [dirty, checkedRecord, settings]);

  const own = settings?.own_server ?? null;
  const savedEndpoint = own?.endpoint ?? null;
  const modelMetadata = checkedRecord?.model_metadata ?? savedEndpoint?.model_metadata ?? {};
  const activeModels = Array.from(
    new Set([
      ...(checkedRecord?.models ?? savedEndpoint?.models ?? []),
      ...Object.keys(drafts),
    ]),
  );

  function draftFor(modelId: string): ModelDraft {
    return drafts[modelId] ?? defaultDraft(modelMetadata[modelId]);
  }

  function updateDraft(modelId: string, patch: Partial<ModelDraft>) {
    setDirty(true);
    setError(null);
    setNotice(null);
    if (patch.contextWindow !== undefined || patch.maxOutputTokens !== undefined) {
      setEditedLimits((prev) => ({ ...prev, [modelId]: true }));
    }
    setDrafts((prev) => ({
      ...prev,
      [modelId]: { ...(prev[modelId] ?? defaultDraft(modelMetadata[modelId])), ...patch },
    }));
  }

  function toggleCapability(modelId: string, cap: OwnServerSlotName, checked: boolean) {
    setDirty(true);
    setError(null);
    setNotice(null);
    setDrafts((prev) =>
      prev[modelId] ? prev : { ...prev, [modelId]: defaultDraft(modelMetadata[modelId]) },
    );
    setOwners((prev) => ({
      ...prev,
      [cap]: checked ? modelId : prev[cap] === modelId ? null : prev[cap],
    }));
    if (checked) {
      setExpanded(modelId);
    }
  }

  function resetDraft() {
    const synced = buildInitialState(settings);
    setMode(synced.mode);
    setBaseUrl(synced.baseUrl);
    setOwners(synced.owners);
    setDrafts(synced.drafts);
    setExpanded(synced.expanded);
    setCheckedRecord(null);
    setApiKey("");
    setClearApiKey(false);
    setEditedLimits({});
    setDirty(false);
    setError(null);
    setNotice(null);
  }

  async function fetchModels() {
    if (!settings || stale || busy || typeof settings.egress_revision !== "number") return;
    const rev = settings.egress_revision;
    const trimmed = baseUrl.trim();
    if (!trimmed) {
      setError("Enter a server address first.");
      return;
    }
    setBusy("Fetching available models…");
    setError(null);
    setNotice(null);
    try {
      const reply = await postOwnServerCheck(rev, trimmed, apiKey.trim() || undefined);
      if (!mounted.current) return;
      if (reply.settings) onSettings(reply.settings);
      const result = reply.check;
      setCheckedRecord(result);
      if (result) {
        const fetchedMeta = result.model_metadata ?? {};
        setBaseUrl(result.base_url);
        setDrafts((prev) => {
          const next = { ...prev };
          for (const modelId of result.models) {
            const meta = fetchedMeta[modelId];
            if (!next[modelId]) {
              next[modelId] = defaultDraft(meta);
            } else if (!editedLimits[modelId] && meta) {
              const savedOwnsModel = OWN_SERVER_SLOTS.some((s) => own?.slots[s]?.model_id === modelId);
              if (!savedOwnsModel) {
                next[modelId] = {
                  ...next[modelId],
                  ...(meta.context_length ? { contextWindow: formatTokenLimit(meta.context_length) } : {}),
                  ...(meta.max_completion_tokens
                    ? { maxOutputTokens: formatTokenLimit(meta.max_completion_tokens) }
                    : {}),
                };
              }
            }
          }
          return next;
        });
        setExpanded((prev) => (prev && result.models.includes(prev) ? prev : result.models[0] ?? prev));
        setNotice(
          result.models.length > 0
            ? `Found ${result.models.length} model${result.models.length === 1 ? "" : "s"} (${result.latency_ms} ms).`
            : "Server responded, but listed 0 models.",
        );
      }
    } catch (reason) {
      if (mounted.current) {
        setError(ownServerFailureText(reason, hostOf(trimmed)));
      }
    } finally {
      if (mounted.current) setBusy(null);
    }
  }

  async function applySettings() {
    if (!settings || stale || busy || typeof settings.egress_revision !== "number") return;
    const initialRevision = settings.egress_revision;
    setError(null);
    setNotice(null);

    if (mode === "near_tee") {
      setBusy("Applying NEAR AI settings…");
      try {
        const hadOwnProviders = Boolean(
          settings.own_server &&
            OWN_SERVER_SLOTS.some((slotName) => settings.own_server?.slot_providers[slotName] === "own_server"),
        );
        if (hadOwnProviders) {
          const next = await onSave(
            ownServerSavePayload({
              revision: initialRevision,
              providers: { text: "near_tee", vision: "near_tee", embedding: "near_tee" },
            }),
          );
          if (mounted.current) {
            onSettings(next);
            setDirty(false);
          }
        }
        if (onScreenPatch && screen?.analysis_enabled && screen.provider === "own_server") {
          const screenOk = await onScreenPatch({ enabled: false });
          if (!screenOk) {
            if (mounted.current) setError("Switched to NEAR AI, but screenshot settings could not be updated.");
            return;
          }
        }
        await onRefresh();
        if (mounted.current) {
          setDirty(false);
          setNotice("Applied NEAR AI settings.");
        }
      } catch (reason) {
        if (mounted.current) setError(ownServerFailureText(reason, own?.host ?? null));
      } finally {
        if (mounted.current) setBusy(null);
      }
      return;
    }

    const trimmed = baseUrl.trim();
    if (!trimmed) {
      setError("Enter your server address first.");
      return;
    }

    setBusy("Applying server settings…");
    try {
      let revision: number = initialRevision;
      let effectiveUrl = own?.base_url ?? trimmed;
      let availableModels = checkedRecord?.models ?? savedEndpoint?.models ?? [];

      const endpointCurrentForUrl =
        Boolean(
          checkedRecord &&
            (checkedRecord.base_url === trimmed || checkedRecord.base_url === effectiveUrl),
        ) ||
        Boolean(
          savedEndpoint &&
            !savedEndpoint.address_changed &&
            own?.base_url === trimmed,
        );

      if (!endpointCurrentForUrl) {
        const reply = await postOwnServerCheck(revision, trimmed, apiKey.trim() || undefined);
        if (!mounted.current) return;
        if (reply.settings) {
          onSettings(reply.settings);
          if (typeof reply.settings.egress_revision === "number") {
            revision = reply.settings.egress_revision;
          }
        }
        if (reply.check) {
          setCheckedRecord(reply.check);
          effectiveUrl = reply.check.base_url;
          availableModels = reply.check.models;
          setBaseUrl(reply.check.base_url);
        }
      } else if (checkedRecord) {
        effectiveUrl = checkedRecord.base_url;
      }

      const slotsPayload: Partial<Record<OwnServerSlotName, OwnServerSlotFields>> = {};
      const providersPayload: Partial<Record<OwnServerSlotName, OwnServerProviderChoice>> = {
        text: owners.text ? "own_server" : "near_tee",
        vision: owners.vision ? "own_server" : "near_tee",
        embedding: owners.embedding ? "own_server" : "near_tee",
      };

      for (const cap of OWN_SERVER_SLOTS) {
        const modelId = owners[cap];
        if (!modelId) {
          const priorSlot = own?.slots[cap];
          if (priorSlot?.enabled) {
            slotsPayload[cap] = {
              model_id: priorSlot.model_id,
              enabled: false,
              max_input_tokens: priorSlot.max_input_tokens,
              max_output_tokens: cap === "embedding" ? 1 : priorSlot.max_output_tokens,
              timeout_seconds: priorSlot.timeout_seconds,
              ...(cap === "embedding" ? { max_batch_size: priorSlot.max_batch_size ?? 16 } : {}),
            };
          }
          continue;
        }
        if (!availableModels.includes(modelId)) {
          setError(`Model '${modelId}' was not returned by ${hostOf(effectiveUrl) ?? "the server"}.`);
          setBusy(null);
          return;
        }
        const draft = draftFor(modelId);
        const contextTokens = parseTokenLimit(draft.contextWindow, OWN_SERVER_LIMITS.maxInputTokens);
        if (contextTokens === null) {
          setError(`Invalid Context window '${draft.contextWindow}' for ${modelId}. Use e.g. 512K, 128K, or 1M.`);
          setBusy(null);
          return;
        }
        const timeout = timeoutField(draft.timeoutSeconds);
        if (timeout === null) {
          setError(`Timeout for ${modelId} must be between ${OWN_SERVER_LIMITS.minTimeoutSeconds} and ${OWN_SERVER_LIMITS.maxTimeoutSeconds} seconds.`);
          setBusy(null);
          return;
        }
        if (cap === "embedding") {
          const batchSize = intField(draft.maxBatchSize, 1, OWN_SERVER_LIMITS.maxBatchSize);
          if (batchSize === null) {
            setError(`Batch size for ${modelId} must be between 1 and ${OWN_SERVER_LIMITS.maxBatchSize}.`);
            setBusy(null);
            return;
          }
          slotsPayload.embedding = {
            model_id: modelId,
            enabled: true,
            max_input_tokens: contextTokens,
            max_output_tokens: 1,
            timeout_seconds: timeout,
            max_batch_size: batchSize,
          };
          continue;
        }
        const outputTokens = parseTokenLimit(draft.maxOutputTokens, OWN_SERVER_LIMITS.maxOutputTokens);
        if (outputTokens === null) {
          setError(`Invalid Max output tokens '${draft.maxOutputTokens}' for ${modelId}. Use e.g. 64K or 8192.`);
          setBusy(null);
          return;
        }
        const temp = temperatureField(draft.temperature);
        if (temp === undefined) {
          setError(`Temperature for ${modelId} must be between 0 and ${OWN_SERVER_LIMITS.maxTemperature}.`);
          setBusy(null);
          return;
        }
        const reasoning = cap === "text" ? draft.textReasoning || null : draft.visionReasoning;
        slotsPayload[cap] = {
          model_id: modelId,
          enabled: true,
          max_input_tokens: contextTokens,
          max_output_tokens: outputTokens,
          timeout_seconds: timeout,
          temperature: temp,
          reasoning_effort: reasoning,
        };
      }

      const savePayload = ownServerSavePayload({
        revision,
        ...(effectiveUrl !== own?.base_url ? { base_url: effectiveUrl } : {}),
        providers: providersPayload,
        slots: slotsPayload,
        acknowledged: true,
        api_key: apiKey.trim() || undefined,
        clear_api_key: clearApiKey,
      });

      const saved = await onSave(savePayload);
      if (!mounted.current) return;
      onSettings(saved);
      setApiKey("");
      setClearApiKey(false);
      setCheckedRecord(null);
      setEditedLimits({});
      setDirty(false);

      if (onScreenPatch) {
        let screenOk = true;
        if (owners.vision) {
          screenOk = await onScreenPatch({ enabled: true, provider: "own_server" });
        } else if (screen?.analysis_enabled && screen.provider === "own_server") {
          screenOk = await onScreenPatch({ enabled: false });
        }
        if (!screenOk) {
          await onRefresh().catch(() => null);
          if (mounted.current) {
            setError("Server settings saved, but screenshot analysis could not be updated.");
          }
          return;
        }
      }

      // Best-effort capability checks so screenshots can use json_schema and
      // embeddings measure their vector width without extra user clicks.
      let warning: string | null = null;
      if (owners.vision && saved.own_server?.slots.vision?.structured_output?.mode !== "json_schema") {
        const visionTimeout = Math.min(
          saved.own_server?.slots.vision?.timeout_seconds ?? 45,
          OWN_SERVER_TEST_MAX_SECONDS,
        );
        await postOwnServerTest(visionTimeout, "vision", "structured_output").catch(() => null);
      }
      if (owners.embedding && saved.own_server?.slots.embedding?.test_required) {
        const embTimeout = Math.min(
          saved.own_server?.slots.embedding?.timeout_seconds ?? 45,
          OWN_SERVER_TEST_MAX_SECONDS,
        );
        const embTest = await postOwnServerTest(embTimeout, "embedding", "embedding").catch(() => null);
        if (!embTest || embTest.outcome !== "passed") {
          warning = "Server settings saved, but memory search vector test did not pass yet. Click Test memory search below to retry.";
        }
      }

      await onRefresh();
      if (mounted.current) {
        if (warning) {
          setError(warning);
        } else {
          setNotice("Settings applied.");
        }
      }
    } catch (reason) {
      if (mounted.current) {
        setError(ownServerFailureText(reason, hostOf(baseUrl.trim()) ?? own?.host ?? null));
      }
    } finally {
      if (mounted.current) setBusy(null);
    }
  }

  const summary = summarizeStatus(settings);
  const effectiveHost = hostOf(checkedRecord?.base_url ?? baseUrl.trim()) ?? own?.host ?? null;
  const effectiveScheme = /^https:\/\//i.test(checkedRecord?.base_url ?? baseUrl.trim())
    ? "HTTPS"
    : "unencrypted HTTP";
  const embeddingActive = Boolean(own?.slot_providers.embedding === "own_server" && own.slots.embedding?.enabled);
  const embeddingSlot = own?.slots.embedding ?? null;

  return (
    <div id={OWN_SERVER_PANEL_ID} className="scroll-mt-2">
      <SettingsRow
        label="Where models run"
        tone={summary.tone}
        status={busy ?? summary.status}
        detail={summary.detail}
      >
        <div className="mt-2 flex flex-col gap-3 text-[11px]">
          <div className="flex flex-wrap gap-4" role="radiogroup" aria-label="Model server provider">
            <label className="flex items-center gap-1.5">
              <input
                type="radio"
                name="own-server-provider"
                aria-label="NEAR AI"
                checked={mode === "near_tee"}
                disabled={Boolean(busy) || stale}
                onChange={() => {
                  setDirty(true);
                  setMode("near_tee");
                  setError(null);
                  setNotice(null);
                }}
              />
              <span>NEAR AI</span>
            </label>
            <label className="flex items-center gap-1.5">
              <input
                type="radio"
                name="own-server-provider"
                aria-label="Your own server"
                checked={mode === "own_server"}
                disabled={Boolean(busy) || stale}
                onChange={() => {
                  setDirty(true);
                  setMode("own_server");
                  setError(null);
                  setNotice(null);
                }}
              />
              <span>Your own server</span>
            </label>
          </div>

          {mode === "own_server" && (
            <div className="flex flex-col gap-2.5" data-testid="own-server-editor">
              <div className="flex flex-wrap items-end gap-2">
                <label className="flex min-w-[220px] flex-1 flex-col gap-1">
                  <span className="text-retro-text/70">Server address</span>
                  <input
                    type="text"
                    aria-label="Server address"
                    placeholder="http://127.0.0.1:18081/v1"
                    className={inputClass}
                    value={baseUrl}
                    disabled={Boolean(busy) || stale}
                    onChange={(e) => {
                      setDirty(true);
                      setBaseUrl(e.target.value);
                      setCheckedRecord(null);
                      setError(null);
                      setNotice(null);
                    }}
                  />
                </label>
                <button
                  type="button"
                  className={settingsActionClass}
                  disabled={Boolean(busy) || stale || !baseUrl.trim()}
                  onClick={() => void fetchModels()}
                >
                  Fetch available models
                </button>
              </div>

              <details className="text-[10px]">
                <summary className="cursor-pointer text-retro-text/60">
                  API key (optional){own?.key_present ? " · saved" : ""}
                </summary>
                <div className="mt-1.5 flex flex-wrap items-center gap-2">
                  <input
                    type="password"
                    aria-label="Server API key"
                    placeholder={own?.key_present ? "Enter new key to replace" : "Optional Bearer token"}
                    className={inputClass + " min-w-[200px] flex-1"}
                    value={apiKey}
                    disabled={Boolean(busy) || stale}
                    onChange={(e) => {
                      setDirty(true);
                      setApiKey(e.target.value);
                      if (e.target.value) setClearApiKey(false);
                    }}
                  />
                  {own?.key_present && (
                    <label className="flex items-center gap-1 text-retro-text/70">
                      <input
                        type="checkbox"
                        checked={clearApiKey}
                        disabled={Boolean(busy) || stale}
                        onChange={(e) => {
                          setDirty(true);
                          setClearApiKey(e.target.checked);
                          if (e.target.checked) setApiKey("");
                        }}
                      />
                      <span>Remove saved key</span>
                    </label>
                  )}
                </div>
              </details>

              {activeModels.length === 0 ? (
                <p className="m-0 rounded border border-retro-text/15 bg-black/15 px-3 py-2 text-retro-text/70">
                  Enter your server URL and click <strong>Fetch available models</strong> (for example{" "}
                  <code>http://127.0.0.1:18081/v1</code>).
                </p>
              ) : (
                <div className="flex flex-col gap-2" data-testid="own-server-models-list">
                  {activeModels.map((modelId) => {
                    const draft = draftFor(modelId);
                    const meta = modelMetadata[modelId];
                    const usesText = owners.text === modelId;
                    const usesVision = owners.vision === modelId;
                    const usesEmbedding = owners.embedding === modelId;
                    const supportsEmbedding =
                      !meta?.capabilities?.length ||
                      meta.capabilities.some((cap) => cap.toLowerCase().includes("embed"));
                    const embeddingToggleDisabled = Boolean(busy) || stale || (!supportsEmbedding && !usesEmbedding);
                    const isOpen = expanded === modelId;
                    const badges: string[] = [];
                    if (usesText) badges.push("Text");
                    if (usesVision) badges.push("Image");
                    if (usesEmbedding) badges.push("Memory");
                    const samplingSummary = meta?.default_parameters
                      ? `Server defaults: temp ${meta.default_parameters.temperature ?? "—"}, top_p ${meta.default_parameters.top_p ?? "—"}${meta.mode_parameters?.non_thinking ? ` (non-thinking: temp ${meta.mode_parameters.non_thinking.temperature ?? "—"}, presence_penalty ${meta.mode_parameters.non_thinking.presence_penalty ?? "—"})` : ""}.`
                      : null;

                    return (
                      <div
                        key={modelId}
                        data-testid={`own-server-model-card-${modelId}`}
                        className="rounded border border-retro-text/20 bg-black/20"
                      >
                        <button
                          type="button"
                          aria-expanded={isOpen}
                          onClick={() => setExpanded(isOpen ? null : modelId)}
                          className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left"
                        >
                          <div className="flex min-w-0 flex-wrap items-center gap-2">
                            <span className="font-mono text-xs text-retro-text">{modelId}</span>
                            {meta?.status && (
                              <span className="rounded bg-white/10 px-1.5 py-0.5 text-[10px] text-retro-text/70">
                                {meta.status}
                              </span>
                            )}
                            {badges.map((badge) => (
                              <span
                                key={badge}
                                className="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] text-emerald-300"
                              >
                                {badge}
                              </span>
                            ))}
                          </div>
                          <span className="text-[10px] text-retro-text/60">{isOpen ? "▾" : "▸"}</span>
                        </button>

                        {isOpen && (
                          <div className="flex flex-col gap-3 border-t border-retro-text/15 px-3 py-2.5">
                            {Boolean(meta?.capabilities?.length || meta?.context_length || meta?.max_completion_tokens) && (
                              <div className="flex flex-wrap items-center justify-between gap-2 text-[10px] text-retro-text/60">
                                <span>
                                  {meta?.capabilities?.length
                                    ? `Server capabilities: ${meta.capabilities.join(", ")}`
                                    : "Server metadata loaded"}
                                </span>
                                {Boolean(meta?.context_length || meta?.max_completion_tokens) && (
                                  <button
                                    type="button"
                                    className={settingsLinkClass}
                                    disabled={Boolean(busy) || stale}
                                    onClick={() =>
                                      updateDraft(modelId, {
                                        ...(meta.context_length
                                          ? { contextWindow: formatTokenLimit(meta.context_length) }
                                          : {}),
                                        ...(meta.max_completion_tokens
                                          ? { maxOutputTokens: formatTokenLimit(meta.max_completion_tokens) }
                                          : {}),
                                      })
                                    }
                                  >
                                    Use server defaults
                                  </button>
                                )}
                              </div>
                            )}
                            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                              <label className="flex flex-col gap-1">
                                <span className="text-retro-text/70">Context window</span>
                                <input
                                  type="text"
                                  aria-label={`${modelId}: Context window`}
                                  className={inputClass}
                                  value={draft.contextWindow}
                                  disabled={Boolean(busy) || stale}
                                  onChange={(e) => updateDraft(modelId, { contextWindow: e.target.value })}
                                />
                              </label>
                              <label className="flex flex-col gap-1">
                                <span className="text-retro-text/70">Max output tokens</span>
                                <input
                                  type="text"
                                  aria-label={`${modelId}: Max output tokens`}
                                  className={inputClass}
                                  value={draft.maxOutputTokens}
                                  disabled={Boolean(busy) || stale}
                                  onChange={(e) => updateDraft(modelId, { maxOutputTokens: e.target.value })}
                                />
                              </label>
                            </div>

                            <div className="flex flex-col gap-1">
                              <span className="text-retro-text/70">Use this model for</span>
                              <div className="flex flex-wrap gap-4">
                                <label className="flex items-center gap-1.5">
                                  <input
                                    type="checkbox"
                                    aria-label={`${modelId}: Text`}
                                    checked={usesText}
                                    disabled={Boolean(busy) || stale}
                                    onChange={(e) => toggleCapability(modelId, "text", e.target.checked)}
                                  />
                                  <span>Text</span>
                                </label>
                                <label className="flex items-center gap-1.5">
                                  <input
                                    type="checkbox"
                                    aria-label={`${modelId}: Image`}
                                    checked={usesVision}
                                    disabled={Boolean(busy) || stale}
                                    onChange={(e) => toggleCapability(modelId, "vision", e.target.checked)}
                                  />
                                  <span>Image (screenshots)</span>
                                </label>
                                <label className="flex items-center gap-1.5">
                                  <input
                                    type="checkbox"
                                    aria-label={`${modelId}: Memory search`}
                                    checked={usesEmbedding}
                                    disabled={embeddingToggleDisabled}
                                    onChange={(e) => toggleCapability(modelId, "embedding", e.target.checked)}
                                  />
                                  <span>
                                    Memory search
                                    {!supportsEmbedding && (
                                      <span className="ml-1 text-retro-text/60">(not supported by this model)</span>
                                    )}
                                  </span>
                                </label>
                              </div>
                            </div>

                            {(usesText || usesVision) && (
                              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                                {usesText && (
                                  <label className="flex flex-col gap-1">
                                    <span className="text-retro-text/70">Chat reasoning</span>
                                    <select
                                      aria-label={`${modelId}: Chat reasoning`}
                                      className={inputClass}
                                      value={draft.textReasoning}
                                      disabled={Boolean(busy) || stale}
                                      onChange={(e) =>
                                        updateDraft(modelId, {
                                          textReasoning: e.target.value as "" | OwnServerReasoningEffort,
                                        })
                                      }
                                    >
                                      <option value="">Model default</option>
                                      <option value="none">Off (fast)</option>
                                      <option value="low">Low</option>
                                      <option value="medium">Medium</option>
                                      <option value="high">High</option>
                                    </select>
                                  </label>
                                )}
                                {usesVision && (
                                  <label className="flex flex-col gap-1">
                                    <span className="text-retro-text/70">Screenshot reasoning</span>
                                    <select
                                      aria-label={`${modelId}: Screenshot reasoning`}
                                      className={inputClass}
                                      value={draft.visionReasoning}
                                      disabled={Boolean(busy) || stale}
                                      onChange={(e) => {
                                        const val = e.target.value as OwnServerReasoningEffort;
                                        if (OWN_SERVER_REASONING_EFFORTS.includes(val)) {
                                          updateDraft(modelId, { visionReasoning: val });
                                        }
                                      }}
                                    >
                                      <option value="none">Off (recommended)</option>
                                      <option value="low">Low</option>
                                      <option value="medium">Medium</option>
                                      <option value="high">High</option>
                                    </select>
                                  </label>
                                )}
                              </div>
                            )}

                            <details className="text-[10px]">
                              <summary className="cursor-pointer text-retro-text/60">Advanced</summary>
                              {samplingSummary && (
                                <p className="m-0 mt-1.5 text-retro-text/60">
                                  {samplingSummary} Leave Temperature blank to use these automatically.
                                </p>
                              )}
                              <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-3">
                                <label className="flex flex-col gap-1">
                                  <span className="text-retro-text/70">Timeout (seconds)</span>
                                  <input
                                    type="text"
                                    aria-label={`${modelId}: Timeout (seconds)`}
                                    className={inputClass}
                                    value={draft.timeoutSeconds}
                                    disabled={Boolean(busy) || stale}
                                    onChange={(e) => updateDraft(modelId, { timeoutSeconds: e.target.value })}
                                  />
                                </label>
                                <label className="flex flex-col gap-1">
                                  <span className="text-retro-text/70">Temperature (optional, 0–2)</span>
                                  <input
                                    type="text"
                                    aria-label={`${modelId}: Temperature`}
                                    className={inputClass}
                                    value={draft.temperature}
                                    disabled={Boolean(busy) || stale}
                                    onChange={(e) => updateDraft(modelId, { temperature: e.target.value })}
                                  />
                                </label>
                                {usesEmbedding && (
                                  <label className="flex flex-col gap-1">
                                    <span className="text-retro-text/70">Inputs per request (1–64)</span>
                                    <input
                                      type="text"
                                      aria-label={`${modelId}: Inputs per request`}
                                      className={inputClass}
                                      value={draft.maxBatchSize}
                                      disabled={Boolean(busy) || stale}
                                      onChange={(e) => updateDraft(modelId, { maxBatchSize: e.target.value })}
                                    />
                                  </label>
                                )}
                              </div>
                            </details>
                          </div>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}

              {embeddingActive && embeddingSlot?.test_required && (
                <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-amber-400/30 bg-amber-500/10 px-3 py-2 text-[10px]">
                  <span className="text-amber-200">
                    Memory search needs one passing test before re-indexing so Seraph knows the vector size.
                  </span>
                  <button
                    type="button"
                    className={settingsActionClass}
                    disabled={Boolean(busy) || stale}
                    onClick={() =>
                      runReindexAction("Testing memory search…", async () => {
                        const result = await postOwnServerTest(
                          Math.min(embeddingSlot.timeout_seconds, OWN_SERVER_TEST_MAX_SECONDS),
                          "embedding",
                          "embedding",
                        );
                        if (result.outcome !== "passed") {
                          throw new Error(result.message ?? result.error_code ?? "Memory search test failed.");
                        }
                        if (mounted.current) {
                          setNotice(
                            result.dimension
                              ? `Memory search verified (${result.dimension} dimensions).`
                              : "Memory search verified.",
                          );
                        }
                      })
                    }
                  >
                    Test memory search
                  </button>
                </div>
              )}

              {embeddingActive && own?.embedding_index && (
                <OwnServerEmbeddingIndex
                  index={own.embedding_index}
                  slot={embeddingSlot}
                  revision={settings?.egress_revision}
                  disabled={Boolean(busy) || stale}
                  runs={runs}
                  host={effectiveHost}
                  run={runReindexAction}
                />
              )}
            </div>
          )}

          {error && (
            <p role="alert" data-testid="own-server-failure" className="m-0 text-rose-400">
              {error}
            </p>
          )}
          {notice && !error && (
            <p role="status" data-testid="own-server-notice" className="m-0 text-emerald-400">
              {notice}
            </p>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-retro-text/15 pt-2">
            <span className="text-[10px] text-retro-text/60">
              {mode === "own_server" && effectiveHost
                ? `Selected tasks go to ${effectiveHost} (${effectiveScheme}). No charge and no fallback to NEAR.`
                : mode === "own_server"
                  ? "Requests go directly to your server with no fallback to NEAR."
                  : "All tasks use NEAR AI."}
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                className={settingsLinkClass}
                disabled={Boolean(busy) || !dirty}
                onClick={resetDraft}
              >
                Cancel
              </button>
              <button
                type="button"
                className={settingsActionClass}
                disabled={Boolean(busy) || stale || !settings}
                onClick={() => void applySettings()}
              >
                Apply
              </button>
            </div>
          </div>
        </div>
      </SettingsRow>
    </div>
  );
}

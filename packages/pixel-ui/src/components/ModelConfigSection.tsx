import { type KeyboardEvent, useCallback, useEffect, useId, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
} from "../types";
import { type SeraphHostBridge } from "../runtime/hostBridge";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

export enum ModelProviderTab {
  OwnServer = "own_server",
  NearTee = "near_tee",
}

export enum TcbStatus {
  UpToDate = "UpToDate",
  OutOfDate = "OutOfDate",
  Unverified = "Unverified",
}

const NEAR_TEE_API_BASE = "https://cloud-api.near.ai/v1";
const NEAR_TEE_TEXT_MODELS = [
  "z-ai/glm-5.3-flash",
  "Qwen/Qwen3.8-27B",
  "deepseek-ai/DeepSeek-V4.1-Flash-1017",
  "Qwen/Qwen3.6-35B-A3B-FP8",
] as const;
const NEAR_TEE_VISION_MODELS = [
  "z-ai/glm-5.3-flash",
  "Qwen/Qwen3.8-27B",
  "Qwen/Qwen3-VL-30B-A3B-Instruct",
  "deepseek-ai/DeepSeek-V4.1-Flash-1017",
] as const;
const NEAR_TEE_EMBEDDING_MODELS = [
  "Qwen/Qwen3-Embedding-0.6B",
] as const;
const DEFAULT_OUTDATED_TCB_BANNER =
  "NEAR reports out-of-date security firmware; admitted via operator override (tee_verified=false).";

interface OwnServerSlotSummary {
  model_id?: string;
  enabled?: boolean;
  max_input_tokens?: number;
  max_output_tokens?: number;
  timeout_seconds?: number;
  temperature?: number | null;
  reasoning_effort?: string | null;
  status?: string;
  reason_code?: string | null;
  reason_label?: string | null;
  consent_current?: boolean;
}

interface NearTeeSlotSummary {
  model_id?: string;
  enabled?: boolean;
  max_input_tokens?: number;
  max_output_tokens?: number;
  timeout_seconds?: number;
  temperature?: number | null;
  catalog_ttl_hours?: number;
  max_batch_size?: number | null;
  allow_outdated_tcb?: boolean;
  tcb_status?: string | null;
  tee_verified?: boolean;
  amber_disclosure?: string | null;
  status?: string;
  reason_code?: string | null;
  consent_current?: boolean;
  catalog_receipt_current?: boolean;
}

interface ModelFabricPayload {
  configuration_status?: string | null;
  error_code?: string | null;
  egress_revision?: number;
  egress_revoked?: boolean;
  active_inference_provider?: string | null;
  own_server?: {
    status?: string;
    base_url?: string | null;
    host?: string | null;
    key_present?: boolean;
    cost_label?: string | null;
    reason_code?: string | null;
    reason_label?: string | null;
    slot_providers?: {
      text?: string;
      vision?: string;
      embedding?: string;
    };
    slots?: {
      text?: OwnServerSlotSummary | null;
      vision?: OwnServerSlotSummary | null;
      embedding?: OwnServerSlotSummary | null;
    };
    endpoint?: {
      models?: string[];
      revision?: number;
    } | null;
  } | null;
  near_tee?: {
    configured?: boolean;
    status?: string;
    key_present?: boolean;
    reason_code?: string | null;
    tcb_status?: string | null;
    tee_verified?: boolean;
    amber_disclosure?: string | null;
    allowlist?: {
      text?: string[];
      vision?: string[];
      embedding?: string[];
    };
    slots?: {
      text?: NearTeeSlotSummary | null;
      vision?: NearTeeSlotSummary | null;
      embedding?: NearTeeSlotSummary | null;
    };
  } | null;
}

export interface ModelConfigSectionProps {
  bridge: SeraphHostBridge;
  mobileLocked?: boolean | null;
  onUpdated?: () => void;
}

async function readApiError(resp: Response, fallback: string): Promise<string> {
  try {
    const body = (await resp.json()) as { detail?: unknown; message?: unknown };
    if (typeof body.detail === "string" && body.detail.trim()) return body.detail.trim();
    if (typeof body.message === "string" && body.message.trim()) return body.message.trim();
    if (body.detail && typeof body.detail === "object") {
      const obj = body.detail as { message?: unknown; code?: unknown };
      if (typeof obj.message === "string" && obj.message.trim()) return obj.message.trim();
      if (typeof obj.code === "string" && obj.code.trim()) return `${fallback} (${obj.code.trim()})`;
    }
  } catch {
    // Ignore non-JSON error responses.
  }
  return `${fallback} (HTTP ${resp.status})`;
}

function statusBadgeTone(status?: string | null): BadgeTone {
  if (status === "ready" || status === "configured") return BadgeTone.Ready;
  if (status === "blocked") return BadgeTone.Blocked;
  if (status === "configuration_required") return BadgeTone.NeedsYou;
  return BadgeTone.Off;
}

function buildOwnServerConsentLabel(
  baseUrl: string,
  textEnabled: boolean,
  visionEnabled: boolean,
): string {
  const purposes: string[] = [];
  if (textEnabled) purposes.push("chat text");
  if (visionEnabled) purposes.push("screenshots");
  const purposeText = purposes.length > 0 ? purposes.join(" and ") : "selected slot requests";
  try {
    const parsed = new URL(baseUrl.trim());
    const transport = parsed.protocol === "https:" ? "HTTPS" : "unencrypted HTTP";
    const host = parsed.hostname.replace(/^\[|\]$/g, "") || "your server";
    return `I allow Seraph to send ${purposeText} over ${transport} to ${host}.`;
  } catch {
    return `I allow Seraph to send ${purposeText} to my own server.`;
  }
}

export function ModelConfigSection({
  bridge,
  mobileLocked = false,
  onUpdated,
}: ModelConfigSectionProps) {
  const [providerTab, setProviderTab] = useState<ModelProviderTab>(ModelProviderTab.OwnServer);
  const [fabric, setFabric] = useState<ModelFabricPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  // Own Server form state
  const [ownBaseUrl, setOwnBaseUrl] = useState("");
  const [ownApiKey, setOwnApiKey] = useState("");
  const [clearOwnKey, setClearOwnKey] = useState(false);
  const [discoveredModels, setDiscoveredModels] = useState<string[]>([]);
  const [ownTextEnabled, setOwnTextEnabled] = useState(false);
  const [ownTextModel, setOwnTextModel] = useState("");
  const [ownVisionEnabled, setOwnVisionEnabled] = useState(false);
  const [ownVisionModel, setOwnVisionModel] = useState("");
  const [ownConsentChecked, setOwnConsentChecked] = useState(false);

  // NEAR AI form state
  const [nearApiKey, setNearApiKey] = useState("");
  const [nearTextModel, setNearTextModel] = useState<string>(NEAR_TEE_TEXT_MODELS[0]);
  const [nearTextConsent, setNearTextConsent] = useState(false);
  const [nearAllowOutdatedTcb, setNearAllowOutdatedTcb] = useState(false);
  const [nearVisionModel, setNearVisionModel] = useState<string>(NEAR_TEE_VISION_MODELS[0]);
  const [nearVisionConsent, setNearVisionConsent] = useState(false);
  const [nearEmbeddingModel, setNearEmbeddingModel] = useState<string>(NEAR_TEE_EMBEDDING_MODELS[0]);
  const [nearEmbeddingConsent, setNearEmbeddingConsent] = useState(false);

  const loadSeqRef = useRef(0);
  const tablistRef = useRef<HTMLDivElement | null>(null);
  const tabIdPrefix = useId();
  const ownTabId = `${tabIdPrefix}-tab-own`;
  const nearTabId = `${tabIdPrefix}-tab-near`;
  const ownPanelId = `${tabIdPrefix}-panel-own`;
  const nearPanelId = `${tabIdPrefix}-panel-near`;

  const selectProviderTab = (next: ModelProviderTab, focusTab = false) => {
    setProviderTab(next);
    if (focusTab) {
      tablistRef.current
        ?.querySelector<HTMLButtonElement>(`[data-provider-tab="${next}"]`)
        ?.focus();
    }
  };

  const handleProviderTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
      event.preventDefault();
      const next =
        providerTab === ModelProviderTab.OwnServer
          ? ModelProviderTab.NearTee
          : ModelProviderTab.OwnServer;
      selectProviderTab(next, true);
    } else if (event.key === "Home") {
      event.preventDefault();
      selectProviderTab(ModelProviderTab.OwnServer, true);
    } else if (event.key === "End") {
      event.preventDefault();
      selectProviderTab(ModelProviderTab.NearTee, true);
    }
  };

  const hydrateFromFabric = useCallback((data: ModelFabricPayload) => {
    const own = data.own_server;
    setOwnBaseUrl(own?.base_url ?? "");
    const models = Array.isArray(own?.endpoint?.models)
      ? own.endpoint.models.filter((m): m is string => typeof m === "string" && m.length > 0)
      : [];
    setDiscoveredModels(models);
    const textOnOwn = own?.slot_providers?.text === "own_server" && Boolean(own?.slots?.text?.enabled);
    const visionOnOwn = own?.slot_providers?.vision === "own_server" && Boolean(own?.slots?.vision?.enabled);
    setOwnTextEnabled(textOnOwn);
    setOwnTextModel(own?.slots?.text?.model_id ?? models[0] ?? "");
    setOwnVisionEnabled(visionOnOwn);
    setOwnVisionModel(own?.slots?.vision?.model_id ?? models[0] ?? "");
    setOwnConsentChecked(false);
    setClearOwnKey(false);

    const nearText = data.near_tee?.slots?.text;
    const nearTextAllow = data.near_tee?.allowlist?.text;
    if (nearText?.model_id) {
      setNearTextModel(nearText.model_id);
    } else if (Array.isArray(nearTextAllow) && nearTextAllow[0]) {
      setNearTextModel(nearTextAllow[0]);
    }
    setNearAllowOutdatedTcb(nearText?.allow_outdated_tcb === true);
    setNearTextConsent(false);

    const nearVision = data.near_tee?.slots?.vision;
    const nearVisionAllow = data.near_tee?.allowlist?.vision;
    if (nearVision?.model_id) {
      setNearVisionModel(nearVision.model_id);
    } else if (Array.isArray(nearVisionAllow) && nearVisionAllow[0]) {
      setNearVisionModel(nearVisionAllow[0]);
    }
    setNearVisionConsent(false);

    const nearEmbedding = data.near_tee?.slots?.embedding;
    const nearEmbeddingAllow = data.near_tee?.allowlist?.embedding;
    if (nearEmbedding?.model_id) {
      setNearEmbeddingModel(nearEmbedding.model_id);
    } else if (Array.isArray(nearEmbeddingAllow) && nearEmbeddingAllow[0]) {
      setNearEmbeddingModel(nearEmbeddingAllow[0]);
    }
    setNearEmbeddingConsent(false);
  }, []);

  const loadConfig = useCallback(async () => {
    if (mobileLocked !== false) return;
    const seq = ++loadSeqRef.current;
    const isCurrent = () => seq === loadSeqRef.current;
    setLoading(true);
    setError(null);
    try {
      const resp = await bridge.apiFetch("/api/settings/model-fabric", { cache: "no-store" });
      if (!isCurrent()) return;
      if (!resp.ok) {
        setError(await readApiError(resp, "Failed to load model settings"));
        return;
      }
      const data = (await resp.json()) as ModelFabricPayload;
      if (!isCurrent()) return;
      setFabric(data);
      hydrateFromFabric(data);
    } catch {
      if (isCurrent()) {
        setError("Failed to load model settings due to a network error.");
      }
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [bridge, mobileLocked, hydrateFromFabric]);

  useEffect(() => {
    if (mobileLocked !== false) return;
    void loadConfig();
    return () => {
      loadSeqRef.current += 1;
    };
  }, [mobileLocked, loadConfig]);

  if (mobileLocked !== false) {
    return null;
  }

  const revision = fabric?.egress_revision;
  const unreadable =
    fabric?.configuration_status === "unreadable"
    || fabric?.configuration_status === "degraded"
    || fabric?.error_code === "configuration_unreadable";
  const canMutate = !loading && busyAction === null && !unreadable && typeof revision === "number" && Number.isSafeInteger(revision);

  const nearAllowlistText =
    Array.isArray(fabric?.near_tee?.allowlist?.text) && fabric.near_tee.allowlist.text.length > 0
      ? fabric.near_tee.allowlist.text.filter((m): m is string => typeof m === "string" && m.trim().length > 0)
      : [...NEAR_TEE_TEXT_MODELS];

  const nearAllowlistVision =
    Array.isArray(fabric?.near_tee?.allowlist?.vision) && fabric.near_tee.allowlist.vision.length > 0
      ? fabric.near_tee.allowlist.vision.filter((m): m is string => typeof m === "string" && m.trim().length > 0)
      : [...NEAR_TEE_VISION_MODELS];

  const nearAllowlistEmbedding =
    Array.isArray(fabric?.near_tee?.allowlist?.embedding) && fabric.near_tee.allowlist.embedding.length > 0
      ? fabric.near_tee.allowlist.embedding.filter((m): m is string => typeof m === "string" && m.trim().length > 0)
      : [...NEAR_TEE_EMBEDDING_MODELS];

  const nearSlotList = [
    fabric?.near_tee?.slots?.text,
    fabric?.near_tee?.slots?.vision,
    fabric?.near_tee?.slots?.embedding,
  ];
  const activeAmberDisclosure =
    fabric?.near_tee?.amber_disclosure
    || nearSlotList.find((slot) => Boolean(slot?.amber_disclosure))?.amber_disclosure
    || null;
  const isOutdatedTcb =
    fabric?.near_tee?.tcb_status === TcbStatus.OutOfDate
    || nearSlotList.some((slot) => slot?.tcb_status === TcbStatus.OutOfDate);
  const showOutdatedTcbBanner = Boolean(isOutdatedTcb || activeAmberDisclosure);

  const modelChoices = Array.from(
    new Set(
      [...discoveredModels, ownTextModel, ownVisionModel].filter(
        (m): m is string => typeof m === "string" && m.trim().length > 0,
      ),
    ),
  );

  const handleFetchOwnModels = async () => {
    if (!canMutate || typeof revision !== "number") return;
    const trimmedUrl = ownBaseUrl.trim();
    if (!trimmedUrl) {
      setError("Enter a server base URL before fetching models.");
      return;
    }
    setBusyAction("own:check");
    setError(null);
    setNotice(null);
    try {
      const body: Record<string, unknown> = {
        expected_policy_revision: revision,
        base_url: trimmedUrl,
      };
      if (ownApiKey.trim()) {
        body.api_key = ownApiKey.trim();
      }
      const resp = await bridge.apiFetch("/api/settings/model-fabric/own-server/check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!resp.ok) {
        setError(await readApiError(resp, "Failed to check your own model server"));
        return;
      }
      const data = (await resp.json()) as ModelFabricPayload & {
        own_server_check?: { models?: string[]; latency_ms?: number; base_url?: string };
      };
      setFabric(data);
      const checkedModels = Array.isArray(data.own_server_check?.models)
        ? data.own_server_check.models.filter((m): m is string => typeof m === "string" && m.length > 0)
        : [];
      setDiscoveredModels(checkedModels);
      if (typeof data.own_server_check?.base_url === "string" && data.own_server_check.base_url) {
        setOwnBaseUrl(data.own_server_check.base_url);
      }
      if (!ownTextModel && checkedModels[0]) setOwnTextModel(checkedModels[0]);
      if (!ownVisionModel && checkedModels[0]) setOwnVisionModel(checkedModels[0]);
      const latency = typeof data.own_server_check?.latency_ms === "number"
        ? ` (${data.own_server_check.latency_ms} ms)`
        : "";
      setNotice(
        checkedModels.length > 0
          ? `Found ${checkedModels.length} model${checkedModels.length === 1 ? "" : "s"}${latency}.`
          : `Server responded${latency}, but listed 0 models.`,
      );
    } catch {
      setError("Failed to reach your own model server.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleSaveOwnServer = async () => {
    if (!canMutate || typeof revision !== "number") return;
    const trimmedUrl = ownBaseUrl.trim();
    if (!trimmedUrl) {
      setError("Enter a server base URL before saving.");
      return;
    }
    if ((ownTextEnabled && !ownTextModel.trim()) || (ownVisionEnabled && !ownVisionModel.trim())) {
      setError("Select a model ID for each enabled own-server slot.");
      return;
    }
    if ((ownTextEnabled || ownVisionEnabled) && !ownConsentChecked) {
      setError("Confirm data egress to your own server before enabling a slot.");
      return;
    }

    setBusyAction("own:save");
    setError(null);
    setNotice(null);
    try {
      const ownPayload: Record<string, unknown> = {
        schema_version: "seraph.own_server.setup.v1",
        base_url: trimmedUrl,
        slot_providers: {
          text: ownTextEnabled ? "own_server" : "near_tee",
          vision: ownVisionEnabled ? "own_server" : "near_tee",
        },
      };
      const slots: Record<string, unknown> = {};
      if (ownTextEnabled) {
        const existing = fabric?.own_server?.slots?.text;
        slots.text = {
          model_id: ownTextModel.trim(),
          enabled: true,
          max_input_tokens: existing?.max_input_tokens ?? 131072,
          max_output_tokens: existing?.max_output_tokens ?? 8192,
          timeout_seconds: existing?.timeout_seconds ?? 120,
          ...(existing?.temperature != null ? { temperature: existing.temperature } : {}),
          ...(existing?.reasoning_effort ? { reasoning_effort: existing.reasoning_effort } : {}),
          data_egress_acknowledged: ownConsentChecked,
        };
      }
      if (ownVisionEnabled) {
        const existing = fabric?.own_server?.slots?.vision;
        slots.vision = {
          model_id: ownVisionModel.trim(),
          enabled: true,
          max_input_tokens: existing?.max_input_tokens ?? 131072,
          max_output_tokens: existing?.max_output_tokens ?? 8192,
          timeout_seconds: existing?.timeout_seconds ?? 120,
          ...(existing?.temperature != null ? { temperature: existing.temperature } : {}),
          ...(existing?.reasoning_effort ? { reasoning_effort: existing.reasoning_effort } : {}),
          data_egress_acknowledged: ownConsentChecked,
        };
      }
      if (Object.keys(slots).length > 0) {
        ownPayload.slots = slots;
      }
      const trimmedKey = ownApiKey.trim();
      if (trimmedKey) {
        ownPayload.api_key = trimmedKey;
      } else if (clearOwnKey) {
        ownPayload.clear_api_key = true;
      }

      const resp = await bridge.apiFetch("/api/settings/model-fabric", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_policy_revision: revision,
          own_server: ownPayload,
        }),
      });
      if (!resp.ok) {
        setError(await readApiError(resp, "Failed to save own-server model settings"));
        return;
      }
      const updated = (await resp.json()) as ModelFabricPayload;
      setOwnApiKey("");
      setClearOwnKey(false);
      setOwnConsentChecked(false);
      setFabric(updated);
      hydrateFromFabric(updated);
      setNotice("Saved Your Own Server settings.");
      onUpdated?.();
    } catch {
      setError("Failed to save own-server settings due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleSaveNearKey = async () => {
    if (!canMutate || typeof revision !== "number") return;
    const trimmedKey = nearApiKey.trim();
    if (!trimmedKey) {
      setError("Enter a NEAR AI API key to save.");
      return;
    }
    setBusyAction("near:key");
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch("/api/settings/model-fabric", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_policy_revision: revision,
          near_tee: {
            schema_version: "seraph.near.tee.setup.v1",
            api_base: NEAR_TEE_API_BASE,
            slots: {},
            api_key: trimmedKey,
          },
        }),
      });
      if (!resp.ok) {
        setError(await readApiError(resp, "Failed to save NEAR AI API key"));
        return;
      }
      const updated = (await resp.json()) as ModelFabricPayload;
      setNearApiKey("");
      setFabric(updated);
      hydrateFromFabric(updated);
      setNotice("Saved NEAR AI API key (stored write-only in Vault).");
      onUpdated?.();
    } catch {
      setError("Failed to save NEAR AI API key due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleSaveNearTextSlot = async () => {
    if (!canMutate || typeof revision !== "number") return;
    if (!nearTextConsent) {
      setError("Confirm NEAR plaintext egress disclosure before enabling the text slot.");
      return;
    }
    setBusyAction("near:slot");
    setError(null);
    setNotice(null);
    try {
      const existing = fabric?.near_tee?.slots?.text;
      const resp = await bridge.apiFetch("/api/settings/model-fabric", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_policy_revision: revision,
          near_tee: {
            schema_version: "seraph.near.tee.setup.v1",
            api_base: NEAR_TEE_API_BASE,
            slots: {
              text: {
                model_id: nearTextModel,
                enabled: true,
                max_input_tokens: existing?.max_input_tokens ?? 8192,
                max_output_tokens: existing?.max_output_tokens ?? 4096,
                timeout_seconds: existing?.timeout_seconds ?? 30,
                catalog_ttl_hours: existing?.catalog_ttl_hours ?? 24,
                ...(typeof existing?.temperature === "number" ? { temperature: existing.temperature } : {}),
                allow_outdated_tcb: nearAllowOutdatedTcb,
                plaintext_provider_egress_acknowledged: nearTextConsent,
              },
            },
          },
        }),
      });
      if (!resp.ok) {
        setError(await readApiError(resp, "Failed to save NEAR AI text slot"));
        return;
      }
      const updated = (await resp.json()) as ModelFabricPayload;
      setNearTextConsent(false);
      setFabric(updated);
      hydrateFromFabric(updated);
      setNotice(`Saved NEAR AI text slot (${nearTextModel}).`);
      onUpdated?.();
    } catch {
      setError("Failed to save NEAR AI text slot due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleSaveNearVisionSlot = async () => {
    if (!canMutate || typeof revision !== "number") return;
    if (!nearVisionConsent) {
      setError("Confirm NEAR screenshot plaintext egress disclosure before enabling the vision slot.");
      return;
    }
    setBusyAction("near:vision");
    setError(null);
    setNotice(null);
    try {
      const existing = fabric?.near_tee?.slots?.vision;
      const resp = await bridge.apiFetch("/api/settings/model-fabric", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_policy_revision: revision,
          near_tee: {
            schema_version: "seraph.near.tee.setup.v1",
            api_base: NEAR_TEE_API_BASE,
            slots: {
              vision: {
                model_id: nearVisionModel,
                enabled: true,
                max_input_tokens: existing?.max_input_tokens ?? 16384,
                max_output_tokens: existing?.max_output_tokens ?? 2048,
                timeout_seconds: existing?.timeout_seconds ?? 60,
                catalog_ttl_hours: existing?.catalog_ttl_hours ?? 24,
                ...(existing?.temperature != null ? { temperature: existing.temperature } : {}),
                screenshot_plaintext_egress_acknowledged: nearVisionConsent,
              },
            },
          },
        }),
      });
      if (!resp.ok) {
        setError(await readApiError(resp, "Failed to save NEAR AI vision slot"));
        return;
      }
      const updated = (await resp.json()) as ModelFabricPayload;
      setNearVisionConsent(false);
      setFabric(updated);
      hydrateFromFabric(updated);
      setNotice(`Saved NEAR AI vision slot (${nearVisionModel}).`);
      onUpdated?.();
    } catch {
      setError("Failed to save NEAR AI vision slot due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleSaveNearEmbeddingSlot = async () => {
    if (!canMutate || typeof revision !== "number") return;
    if (!nearEmbeddingConsent) {
      setError("Confirm NEAR plaintext egress disclosure before enabling the embedding slot.");
      return;
    }
    setBusyAction("near:embedding");
    setError(null);
    setNotice(null);
    try {
      const existing = fabric?.near_tee?.slots?.embedding;
      const resp = await bridge.apiFetch("/api/settings/model-fabric", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          expected_policy_revision: revision,
          near_tee: {
            schema_version: "seraph.near.tee.setup.v1",
            api_base: NEAR_TEE_API_BASE,
            slots: {
              embedding: {
                model_id: nearEmbeddingModel,
                enabled: true,
                max_input_tokens: existing?.max_input_tokens ?? 8192,
                max_output_tokens: existing?.max_output_tokens ?? 1,
                timeout_seconds: existing?.timeout_seconds ?? 30,
                catalog_ttl_hours: existing?.catalog_ttl_hours ?? 24,
                max_batch_size: existing?.max_batch_size ?? 16,
                plaintext_provider_egress_acknowledged: nearEmbeddingConsent,
              },
            },
          },
        }),
      });
      if (!resp.ok) {
        setError(await readApiError(resp, "Failed to save NEAR AI embedding slot"));
        return;
      }
      const updated = (await resp.json()) as ModelFabricPayload;
      setNearEmbeddingConsent(false);
      setFabric(updated);
      hydrateFromFabric(updated);
      setNotice(`Saved NEAR AI embedding slot (${nearEmbeddingModel}).`);
      onUpdated?.();
    } catch {
      setError("Failed to save NEAR AI embedding slot due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleNearCatalogCheck = async () => {
    if (!canMutate || typeof revision !== "number") return;
    setBusyAction("near:check");
    setError(null);
    setNotice(null);
    try {
      const resp = await bridge.apiFetch("/api/settings/model-fabric/near-tee/catalog-check", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ expected_policy_revision: revision }),
      });
      if (!resp.ok) {
        setError(await readApiError(resp, "NEAR AI catalog check failed"));
        return;
      }
      const updated = (await resp.json()) as ModelFabricPayload;
      setFabric(updated);
      hydrateFromFabric(updated);
      setNotice("NEAR AI catalog check completed.");
      onUpdated?.();
    } catch {
      setError("NEAR AI catalog check failed due to a network error.");
    } finally {
      setBusyAction(null);
    }
  };

  return (
    <div className="px-sidebar-stack" data-testid="model-config-section">
      <div className="px-row-between">
        <span className="px-label">Model Providers</span>
        <div
          ref={tablistRef}
          className="px-row-gap"
          role="tablist"
          aria-label="Model providers"
        >
          <PixelButton
            id={ownTabId}
            type="button"
            role="tab"
            aria-selected={providerTab === ModelProviderTab.OwnServer}
            aria-controls={ownPanelId}
            tabIndex={providerTab === ModelProviderTab.OwnServer ? 0 : -1}
            variant={providerTab === ModelProviderTab.OwnServer ? ButtonVariant.Primary : ButtonVariant.Ghost}
            onClick={() => selectProviderTab(ModelProviderTab.OwnServer)}
            onKeyDown={handleProviderTabKeyDown}
            data-provider-tab={ModelProviderTab.OwnServer}
            data-testid="model-provider-tab-own"
          >
            <span>Your Own Server</span>
          </PixelButton>
          <PixelButton
            id={nearTabId}
            type="button"
            role="tab"
            aria-selected={providerTab === ModelProviderTab.NearTee}
            aria-controls={nearPanelId}
            tabIndex={providerTab === ModelProviderTab.NearTee ? 0 : -1}
            variant={providerTab === ModelProviderTab.NearTee ? ButtonVariant.Primary : ButtonVariant.Ghost}
            onClick={() => selectProviderTab(ModelProviderTab.NearTee)}
            onKeyDown={handleProviderTabKeyDown}
            data-provider-tab={ModelProviderTab.NearTee}
            data-testid="model-provider-tab-near"
          >
            <span>NEAR AI</span>
          </PixelButton>
        </div>
      </div>

      {notice ? (
        <div className="px-muted" role="status" data-testid="model-config-notice">
          {notice}
        </div>
      ) : null}
      {error ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted" role="alert" data-testid="model-config-error">
            {error}
          </div>
        </PixelFrame>
      ) : null}

      {loading && !fabric ? (
        <div className="px-muted">Loading model provider settings…</div>
      ) : unreadable ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted">
            Model settings could not be read cleanly. Refresh Settings before making changes.
          </div>
        </PixelFrame>
      ) : providerTab === ModelProviderTab.OwnServer ? (
        <PixelFrame
          id={ownPanelId}
          role="tabpanel"
          aria-labelledby={ownTabId}
          className="px-editor-card"
          data-testid="own-server-config-panel"
        >
          <div className="px-row-between">
            <strong>Your Own Server</strong>
            <PixelBadge tone={statusBadgeTone(fabric?.own_server?.status)}>
              {fabric?.own_server?.status ?? "not_configured"}
            </PixelBadge>
          </div>
          <details>
            <summary className="px-muted" style={{ cursor: "pointer" }}>Technical details</summary>
            <div className="px-muted">
              Private OpenAI-compatible routing (ADR-040)
              {typeof revision === "number" ? ` · policy rev ${revision}` : ""}
            </div>
          </details>
          <div className="px-muted">
            Connect an OpenAI-compatible server on this computer, LAN, or Tailscale. Zero provider fees.
          </div>
          {fabric?.own_server?.key_present ? (
            <div className="px-muted">API key stored (write-only).</div>
          ) : null}

          <label className="px-form-row">
            <span className="px-label">Server Base URL</span>
            <input
              className="px-input"
              aria-label="Own Server Base URL"
              placeholder="http://127.0.0.1:18081/v1"
              autoComplete="off"
              value={ownBaseUrl}
              disabled={busyAction !== null}
              onChange={(e) => setOwnBaseUrl(e.target.value)}
            />
          </label>

          <label className="px-form-row">
            <span className="px-label">API Key (optional, write-only)</span>
            <input
              className="px-input"
              type="password"
              aria-label="Own Server API Key"
              placeholder={fabric?.own_server?.key_present ? "Leave blank to keep stored key" : "Optional bearer token"}
              autoComplete="off"
              value={ownApiKey}
              disabled={busyAction !== null}
              onChange={(e) => {
                setOwnApiKey(e.target.value);
                if (e.target.value.trim()) setClearOwnKey(false);
              }}
            />
          </label>

          {fabric?.own_server?.key_present ? (
            <label className="px-row-gap">
              <input
                type="checkbox"
                checked={clearOwnKey}
                disabled={busyAction !== null || Boolean(ownApiKey.trim())}
                onChange={(e) => setClearOwnKey(e.target.checked)}
              />
              <span className="px-muted">Remove stored server API key</span>
            </label>
          ) : null}

          <div className="px-row-gap">
            <PixelButton
              variant={ButtonVariant.Secondary}
              disabled={!canMutate || !ownBaseUrl.trim()}
              onClick={() => void handleFetchOwnModels()}
            >
              <PixelIcon name={PixelIconName.Refresh} />
              <span>{busyAction === "own:check" ? "Checking…" : "Fetch Models"}</span>
            </PixelButton>
          </div>

          <div className="px-editor-grid">
            <div className="px-sidebar-stack">
              <label className="px-row-gap">
                <input
                  type="checkbox"
                  aria-label="Use Own Server for Text"
                  checked={ownTextEnabled}
                  disabled={busyAction !== null}
                  onChange={(e) => setOwnTextEnabled(e.target.checked)}
                />
                <span className="px-label">Text (Chat) Slot</span>
              </label>
              {modelChoices.length > 0 ? (
                <select
                  className="px-select"
                  aria-label="Own Server Text Model"
                  value={ownTextModel}
                  disabled={busyAction !== null || !ownTextEnabled}
                  onChange={(e) => setOwnTextModel(e.target.value)}
                >
                  <option value="">Select text model…</option>
                  {modelChoices.map((id) => (
                    <option key={id} value={id}>{id}</option>
                  ))}
                </select>
              ) : (
                <input
                  className="px-input"
                  aria-label="Own Server Text Model"
                  placeholder="Model ID (or click Fetch Models)"
                  value={ownTextModel}
                  disabled={busyAction !== null || !ownTextEnabled}
                  onChange={(e) => setOwnTextModel(e.target.value)}
                />
              )}
            </div>

            <div className="px-sidebar-stack">
              <label className="px-row-gap">
                <input
                  type="checkbox"
                  aria-label="Use Own Server for Vision"
                  checked={ownVisionEnabled}
                  disabled={busyAction !== null}
                  onChange={(e) => setOwnVisionEnabled(e.target.checked)}
                />
                <span className="px-label">Vision (Screenshots) Slot</span>
              </label>
              {modelChoices.length > 0 ? (
                <select
                  className="px-select"
                  aria-label="Own Server Vision Model"
                  value={ownVisionModel}
                  disabled={busyAction !== null || !ownVisionEnabled}
                  onChange={(e) => setOwnVisionModel(e.target.value)}
                >
                  <option value="">Select vision model…</option>
                  {modelChoices.map((id) => (
                    <option key={id} value={id}>{id}</option>
                  ))}
                </select>
              ) : (
                <input
                  className="px-input"
                  aria-label="Own Server Vision Model"
                  placeholder="Model ID (or click Fetch Models)"
                  value={ownVisionModel}
                  disabled={busyAction !== null || !ownVisionEnabled}
                  onChange={(e) => setOwnVisionModel(e.target.value)}
                />
              )}
            </div>
          </div>

          {ownTextEnabled || ownVisionEnabled ? (
            <label className="px-row-gap">
              <input
                type="checkbox"
                aria-label="Confirm own server data egress"
                checked={ownConsentChecked}
                disabled={busyAction !== null}
                onChange={(e) => setOwnConsentChecked(e.target.checked)}
              />
              <span className="px-muted" data-testid="own-server-consent-label">
                {buildOwnServerConsentLabel(ownBaseUrl, ownTextEnabled, ownVisionEnabled)}
              </span>
            </label>
          ) : null}

          <div className="px-row-gap">
            <PixelButton
              variant={ButtonVariant.Primary}
              disabled={!canMutate || !ownBaseUrl.trim()}
              onClick={() => void handleSaveOwnServer()}
            >
              <PixelIcon name={PixelIconName.Check} />
              <span>{busyAction === "own:save" ? "Saving…" : "Save Own Server"}</span>
            </PixelButton>
          </div>
        </PixelFrame>
      ) : (
        <PixelFrame
          id={nearPanelId}
          role="tabpanel"
          aria-labelledby={nearTabId}
          className="px-editor-card"
          data-testid="near-tee-config-panel"
        >
          <div className="px-row-between">
            <strong>NEAR AI (Private Cloud)</strong>
            <PixelBadge tone={fabric?.near_tee?.key_present ? BadgeTone.Ready : BadgeTone.NeedsYou}>
              {fabric?.near_tee?.key_present ? "API Key Stored" : "No API Key"}
            </PixelBadge>
          </div>
          <div className="px-muted">
            TEE-hosted per NEAR catalog (closed allowlist). API keys are stored write-only and never echoed back.
          </div>

          <label className="px-form-row">
            <span className="px-label">NEAR AI API Key (write-only)</span>
            <input
              className="px-input"
              type="password"
              aria-label="NEAR AI API Key"
              placeholder={fabric?.near_tee?.key_present ? "Enter new key to replace stored key" : "Paste NEAR AI API key"}
              autoComplete="off"
              value={nearApiKey}
              disabled={busyAction !== null}
              onChange={(e) => setNearApiKey(e.target.value)}
            />
          </label>

          <div className="px-row-gap">
            <PixelButton
              variant={ButtonVariant.Primary}
              disabled={!canMutate || !nearApiKey.trim()}
              onClick={() => void handleSaveNearKey()}
            >
              <PixelIcon name={PixelIconName.Check} />
              <span>{busyAction === "near:key" ? "Saving Key…" : "Save NEAR Key"}</span>
            </PixelButton>
            <PixelButton
              variant={ButtonVariant.Secondary}
              disabled={!canMutate}
              onClick={() => void handleNearCatalogCheck()}
            >
              <PixelIcon name={PixelIconName.Refresh} />
              <span>{busyAction === "near:check" ? "Checking…" : "Check Catalog"}</span>
            </PixelButton>
          </div>

          {showOutdatedTcbBanner ? (
            <PixelFrame
              variant={FrameVariant.Alert}
              className="px-editor-card"
              role="status"
              data-testid="near-outdated-tcb-banner"
              style={{
                borderColor: "var(--px-warn, #d97706)",
                backgroundColor: "rgba(217, 119, 6, 0.12)",
              }}
            >
              <div className="px-row-between">
                <strong>Out-of-date security firmware (tee_verified=false)</strong>
                <PixelBadge tone={BadgeTone.NeedsYou}>OutOfDate</PixelBadge>
              </div>
              <div className="px-muted">
                {activeAmberDisclosure ?? DEFAULT_OUTDATED_TCB_BANNER}
              </div>
            </PixelFrame>
          ) : null}

          <div className="px-sidebar-stack">
            <div className="px-label">NEAR AI Slot Summary</div>
            <ul className="px-list">
              {(["text", "vision", "embedding"] as const).map((slotKey) => {
                const slot = fabric?.near_tee?.slots?.[slotKey];
                return (
                  <li key={slotKey} className="px-list-item">
                    <div className="px-row-between">
                      <strong>{slotKey.toUpperCase()}</strong>
                      <div className="px-row-gap">
                        {slot?.tcb_status === TcbStatus.OutOfDate ? (
                          <PixelBadge tone={BadgeTone.NeedsYou}>{TcbStatus.OutOfDate}</PixelBadge>
                        ) : null}
                        <PixelBadge tone={statusBadgeTone(slot?.status)}>
                          {slot?.status ?? "disabled"}
                        </PixelBadge>
                      </div>
                    </div>
                    <div className="px-muted">
                      Model: {slot?.model_id ?? "Not configured"}
                      {slot?.reason_code ? ` · ${slot.reason_code}` : ""}
                    </div>
                  </li>
                );
              })}
            </ul>
          </div>

          <div className="px-sidebar-stack">
            <label className="px-form-row">
              <span className="px-label">Chat (Text) Allowlisted Model</span>
              <select
                className="px-select"
                aria-label="NEAR AI Text Model"
                value={nearTextModel}
                disabled={busyAction !== null}
                onChange={(e) => setNearTextModel(e.target.value)}
              >
                {nearAllowlistText.map((id) => (
                  <option key={id} value={id}>{id}</option>
                ))}
              </select>
            </label>

            <label className="px-row-gap">
              <input
                type="checkbox"
                aria-label="Allow outdated TCB for non-sensitive chat"
                data-testid="near-allow-outdated-tcb-toggle"
                checked={nearAllowOutdatedTcb}
                disabled={busyAction !== null}
                onChange={(e) => setNearAllowOutdatedTcb(e.target.checked)}
              />
              <span className="px-muted">
                Allow out-of-date security firmware for non-sensitive chat only (keeps <code>tee_verified=false</code>; never applies to vault, screenshots, embeddings, connectors, or code).
              </span>
            </label>

            <label className="px-row-gap">
              <input
                type="checkbox"
                aria-label="Confirm NEAR plaintext disclosure"
                checked={nearTextConsent}
                disabled={busyAction !== null}
                onChange={(e) => setNearTextConsent(e.target.checked)}
              />
              <span className="px-muted">
                I understand NEAR sees chat requests as plain text over HTTPS (no end-to-end encryption).
              </span>
            </label>

            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Secondary}
                disabled={!canMutate || !nearTextConsent}
                onClick={() => void handleSaveNearTextSlot()}
              >
                <span>{busyAction === "near:slot" ? "Saving Slot…" : "Save NEAR Text Slot"}</span>
              </PixelButton>
            </div>
          </div>

          <div className="px-sidebar-stack" data-testid="near-vision-slot-form">
            <label className="px-form-row">
              <span className="px-label">Vision (Screenshots) Allowlisted Model</span>
              <select
                className="px-select"
                aria-label="NEAR AI Vision Model"
                value={nearVisionModel}
                disabled={busyAction !== null}
                onChange={(e) => setNearVisionModel(e.target.value)}
              >
                {nearAllowlistVision.map((id) => (
                  <option key={id} value={id}>{id}</option>
                ))}
              </select>
            </label>

            <label className="px-row-gap">
              <input
                type="checkbox"
                aria-label="Confirm NEAR screenshot plaintext disclosure"
                checked={nearVisionConsent}
                disabled={busyAction !== null}
                onChange={(e) => setNearVisionConsent(e.target.checked)}
              />
              <span className="px-muted">
                I understand NEAR sees screenshots as plain text over HTTPS (UpToDate attestation required; never overridden).
              </span>
            </label>

            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Secondary}
                disabled={!canMutate || !nearVisionConsent}
                onClick={() => void handleSaveNearVisionSlot()}
              >
                <span>{busyAction === "near:vision" ? "Saving Vision…" : "Save NEAR Vision Slot"}</span>
              </PixelButton>
            </div>
          </div>

          <div className="px-sidebar-stack" data-testid="near-embedding-slot-form">
            <label className="px-form-row">
              <span className="px-label">Embedding Allowlisted Model</span>
              <select
                className="px-select"
                aria-label="NEAR AI Embedding Model"
                value={nearEmbeddingModel}
                disabled={busyAction !== null}
                onChange={(e) => setNearEmbeddingModel(e.target.value)}
              >
                {nearAllowlistEmbedding.map((id) => (
                  <option key={id} value={id}>{id}</option>
                ))}
              </select>
            </label>

            <label className="px-row-gap">
              <input
                type="checkbox"
                aria-label="Confirm NEAR embedding plaintext disclosure"
                checked={nearEmbeddingConsent}
                disabled={busyAction !== null}
                onChange={(e) => setNearEmbeddingConsent(e.target.checked)}
              />
              <span className="px-muted">
                I understand NEAR sees embedding inputs as plain text over HTTPS (UpToDate attestation required; never overridden).
              </span>
            </label>

            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Secondary}
                disabled={!canMutate || !nearEmbeddingConsent}
                onClick={() => void handleSaveNearEmbeddingSlot()}
              >
                <span>{busyAction === "near:embedding" ? "Saving Embedding…" : "Save NEAR Embedding Slot"}</span>
              </PixelButton>
            </div>
          </div>
        </PixelFrame>
      )}
    </div>
  );
}

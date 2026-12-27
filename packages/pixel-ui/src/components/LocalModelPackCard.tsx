import { useCallback, useEffect, useRef, useState } from "react";
import type { SeraphHostBridge } from "../runtime/hostBridge";
import { humanizeError } from "../lib/humanErrors";
import { BadgeTone, ButtonVariant, FrameVariant } from "../types";
import { PixelBadge, PixelButton, PixelFrame } from "./primitives";

export enum ManifestPinStatus {
  Pinned = "pinned",
  PendingReview = "pending_review",
}

export enum LocalPackStatus {
  Uninstalled = "uninstalled",
  InstalledStopped = "installed_stopped",
  Running = "running",
  Tampered = "tampered",
  Error = "error",
}

export interface LocalModelPackItem {
  pack_id: string;
  display_name: string;
  pin_status: ManifestPinStatus;
  status: LocalPackStatus;
  default_port: number;
  active_port?: number | null;
  bind_host: string;
  endpoint_url?: string | null;
  context_length: number;
  model_filename: string;
  binary_sha256?: string | null;
  model_sha256?: string | null;
  binary_max_bytes: number;
  model_max_bytes: number;
  custom_kernels: boolean;
  pid?: number | null;
  error_code?: string | null;
  error_message?: string | null;
  blocked_reason?: string | null;
  fallback_to_near_ai: boolean;
  notes: string;
}

export interface LocalOnnxBundleItem {
  model_id: string;
  bundle_slug: string;
  display_name: string;
  pin_status: ManifestPinStatus;
  status: LocalPackStatus;
  dimension: number;
  max_tokens: number;
  license_id: string;
  vram_mib: number;
  cpu_only: boolean;
  lexical_fallback_when_uninstalled: boolean;
  runtime_available: boolean;
  bundle_sha256?: string | null;
  model_max_bytes: number;
  tokenizer_max_bytes: number;
  bundle_dir?: string | null;
  error_code?: string | null;
  error_message?: string | null;
  fallback_to_near_ai: boolean;
}

export interface LocalPacksInventoryPayload {
  default_provider: string;
  default_slots_disabled: boolean;
  opt_in_only: boolean;
  silent_fallback_to_near_ai: boolean;
  packs: LocalModelPackItem[];
  local_onnx_bundles: LocalOnnxBundleItem[];
}

export interface LocalModelPackCardProps {
  bridge: SeraphHostBridge;
  /** Fail-closed default: locked/hidden on paired mobile unless explicitly false. */
  mobileLocked?: boolean | null;
}

function isManifestPinStatus(value: unknown): value is ManifestPinStatus {
  return value === ManifestPinStatus.Pinned || value === ManifestPinStatus.PendingReview;
}

function isLocalPackStatus(value: unknown): value is LocalPackStatus {
  return (
    value === LocalPackStatus.Uninstalled
    || value === LocalPackStatus.InstalledStopped
    || value === LocalPackStatus.Running
    || value === LocalPackStatus.Tampered
    || value === LocalPackStatus.Error
  );
}

function isNullableString(value: unknown): value is string | null | undefined {
  return value === undefined || value === null || typeof value === "string";
}

function isNullableInt(value: unknown): value is number | null | undefined {
  return value === undefined || value === null || (typeof value === "number" && Number.isInteger(value));
}

function isValidPackItem(raw: unknown): raw is LocalModelPackItem {
  if (!raw || typeof raw !== "object") return false;
  const p = raw as Partial<LocalModelPackItem>;
  return (
    typeof p.pack_id === "string"
    && p.pack_id.length > 0
    && typeof p.display_name === "string"
    && isManifestPinStatus(p.pin_status)
    && isLocalPackStatus(p.status)
    && typeof p.default_port === "number"
    && Number.isInteger(p.default_port)
    && isNullableInt(p.active_port)
    && typeof p.bind_host === "string"
    && isNullableString(p.endpoint_url)
    && typeof p.context_length === "number"
    && Number.isInteger(p.context_length)
    && typeof p.model_filename === "string"
    && isNullableString(p.binary_sha256)
    && isNullableString(p.model_sha256)
    && typeof p.binary_max_bytes === "number"
    && typeof p.model_max_bytes === "number"
    && typeof p.custom_kernels === "boolean"
    && isNullableInt(p.pid)
    && isNullableString(p.error_code)
    && isNullableString(p.error_message)
    && isNullableString(p.blocked_reason)
    && typeof p.fallback_to_near_ai === "boolean"
    && typeof p.notes === "string"
  );
}

function isValidOnnxItem(raw: unknown): raw is LocalOnnxBundleItem {
  if (!raw || typeof raw !== "object") return false;
  const b = raw as Partial<LocalOnnxBundleItem>;
  return (
    typeof b.model_id === "string"
    && b.model_id.length > 0
    && typeof b.bundle_slug === "string"
    && typeof b.display_name === "string"
    && isManifestPinStatus(b.pin_status)
    && isLocalPackStatus(b.status)
    && typeof b.dimension === "number"
    && Number.isInteger(b.dimension)
    && typeof b.max_tokens === "number"
    && Number.isInteger(b.max_tokens)
    && typeof b.license_id === "string"
    && typeof b.vram_mib === "number"
    && Number.isInteger(b.vram_mib)
    && typeof b.cpu_only === "boolean"
    && typeof b.lexical_fallback_when_uninstalled === "boolean"
    && typeof b.runtime_available === "boolean"
    && isNullableString(b.bundle_sha256)
    && typeof b.model_max_bytes === "number"
    && typeof b.tokenizer_max_bytes === "number"
    && isNullableString(b.bundle_dir)
    && isNullableString(b.error_code)
    && isNullableString(b.error_message)
    && typeof b.fallback_to_near_ai === "boolean"
  );
}

function isValidInventoryPayload(raw: unknown): raw is LocalPacksInventoryPayload {
  if (!raw || typeof raw !== "object") return false;
  const inv = raw as Partial<LocalPacksInventoryPayload>;
  return (
    typeof inv.default_provider === "string"
    && typeof inv.default_slots_disabled === "boolean"
    && typeof inv.opt_in_only === "boolean"
    && typeof inv.silent_fallback_to_near_ai === "boolean"
    && Array.isArray(inv.packs)
    && inv.packs.every(isValidPackItem)
    && Array.isArray(inv.local_onnx_bundles)
    && inv.local_onnx_bundles.every(isValidOnnxItem)
  );
}

function statusBadgeTone(status: LocalPackStatus): BadgeTone {
  switch (status) {
    case LocalPackStatus.Running:
      return BadgeTone.Ready;
    case LocalPackStatus.InstalledStopped:
      return BadgeTone.Working;
    case LocalPackStatus.Tampered:
    case LocalPackStatus.Error:
      return BadgeTone.Blocked;
    default:
      return BadgeTone.Off;
  }
}

function statusLabel(status: LocalPackStatus): string {
  switch (status) {
    case LocalPackStatus.Running:
      return "Running";
    case LocalPackStatus.InstalledStopped:
      return "Installed (Stopped)";
    case LocalPackStatus.Tampered:
      return "TAMPERED / Integrity Error";
    case LocalPackStatus.Error:
      return "Error (Blocked)";
    default:
      return "Uninstalled";
  }
}

function shortDigest(digest: string | null | undefined): string {
  if (!digest) return "pending review";
  return digest.length > 16 ? `${digest.slice(0, 12)}...` : digest;
}

function encodePathSegments(id: string): string {
  return id
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

async function readErrorMessage(resp: Response, fallback: string): Promise<string> {
  try {
    const payload = (await resp.json()) as { detail?: unknown };
    if (typeof payload.detail === "string" && payload.detail.trim()) {
      return humanizeError(payload.detail, resp.status).summary;
    }
    if (payload.detail && typeof payload.detail === "object") {
      const detailObj = payload.detail as { code?: unknown; message?: unknown };
      if (typeof detailObj.message === "string" && detailObj.message.trim()) {
        return detailObj.message.trim();
      }
      if (typeof detailObj.code === "string" && detailObj.code.trim()) {
        return humanizeError(detailObj.code, resp.status).summary;
      }
    }
  } catch {
    // Non-JSON error body; fall through.
  }
  return `${fallback} (HTTP ${resp.status}).`;
}

export function LocalModelPackCard({
  bridge,
  mobileLocked = true,
}: LocalModelPackCardProps) {
  const [inventory, setInventory] = useState<LocalPacksInventoryPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [packConsents, setPackConsents] = useState<Record<string, boolean>>({});
  const [onnxConsents, setOnnxConsents] = useState<Record<string, boolean>>({});
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const controllerRef = useRef<AbortController | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      controllerRef.current?.abort();
      controllerRef.current = null;
    };
  }, []);

  const beginRequest = useCallback((): AbortController => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    return controller;
  }, []);

  const loadInventory = useCallback(async () => {
    if (mobileLocked !== false) return;
    const controller = beginRequest();
    setLoading(true);
    setBusyKey(null);
    setError(null);
    try {
      const resp = await bridge.apiFetch("/api/model-fabric/local-packs", {
        cache: "no-store",
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!resp.ok) {
        setInventory(null);
        setError(await readErrorMessage(resp, "Could not load local model packs"));
        return;
      }
      let data: unknown;
      try {
        data = await resp.json();
      } catch {
        if (!mountedRef.current || controller.signal.aborted) return;
        setInventory(null);
        setError("Local model pack inventory response was malformed.");
        return;
      }
      if (!mountedRef.current || controller.signal.aborted) return;
      if (!isValidInventoryPayload(data)) {
        setInventory(null);
        setError("Local model pack inventory failed payload validation.");
        return;
      }
      setInventory(data);
    } catch {
      if (mountedRef.current && !controller.signal.aborted) {
        setInventory(null);
        setError("Could not load local model packs due to a network error.");
      }
    } finally {
      if (mountedRef.current && controllerRef.current === controller) {
        setLoading(false);
      }
    }
  }, [beginRequest, bridge, mobileLocked]);

  useEffect(() => {
    if (mobileLocked === false) {
      void loadInventory();
    } else {
      controllerRef.current?.abort();
      controllerRef.current = null;
      setBusyKey(null);
      setLoading(false);
      setInventory(null);
      setError(null);
      setNotice(null);
    }
  }, [mobileLocked, loadInventory]);

  const mutateAsset = useCallback(
    async (
      actionKey: string,
      path: string,
      successMessage: string,
      body?: Record<string, unknown>,
      onSuccessReset?: () => void,
    ) => {
      if (mobileLocked !== false || busyKey !== null) return;
      const controller = beginRequest();
      setBusyKey(actionKey);
      setError(null);
      setNotice(null);
      try {
        const resp = await bridge.apiFetch(path, {
          method: "POST",
          cache: "no-store",
          signal: controller.signal,
          ...(body
            ? {
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body),
              }
            : {}),
        });
        if (!mountedRef.current || controller.signal.aborted) return;
        if (!resp.ok) {
          setError(await readErrorMessage(resp, `Action '${actionKey}' failed`));
          return;
        }
        let updated: unknown;
        try {
          updated = await resp.json();
        } catch {
          if (!mountedRef.current || controller.signal.aborted) return;
          setError(`Action '${actionKey}' returned malformed JSON.`);
          return;
        }
        if (!mountedRef.current || controller.signal.aborted) return;
        if (isValidPackItem(updated)) {
          setInventory((prev) =>
            prev
              ? {
                  ...prev,
                  packs: prev.packs.map((p) => (p.pack_id === updated.pack_id ? updated : p)),
                }
              : prev,
          );
          onSuccessReset?.();
          setNotice(successMessage);
        } else if (isValidOnnxItem(updated)) {
          setInventory((prev) =>
            prev
              ? {
                  ...prev,
                  local_onnx_bundles: prev.local_onnx_bundles.map((b) =>
                    b.model_id === updated.model_id ? updated : b,
                  ),
                }
              : prev,
          );
          onSuccessReset?.();
          setNotice(successMessage);
        } else {
          setError(`Action '${actionKey}' returned an unexpected payload shape.`);
        }
      } catch {
        if (mountedRef.current && !controller.signal.aborted) {
          setError(`Action '${actionKey}' failed due to a network error.`);
        }
      } finally {
        if (mountedRef.current && controllerRef.current === controller) {
          setBusyKey(null);
        }
      }
    },
    [beginRequest, bridge, busyKey, mobileLocked],
  );

  if (mobileLocked !== false) {
    return (
      <PixelFrame variant={FrameVariant.Recessed} className="px-card" data-testid="local-model-pack-mobile-locked">
        <div className="px-row-between">
          <strong className="px-label">Opt-In Local Models &amp; CPU Embeddings</strong>
          <PixelBadge tone={BadgeTone.Off}>Desktop Only</PixelBadge>
        </div>
        <div className="px-muted">
          Local model packs and CPU ONNX embeddings are locked on paired mobile devices and managed on desktop/web only.
        </div>
      </PixelFrame>
    );
  }

  return (
    <PixelFrame variant={FrameVariant.Gold} className="px-editor-card" data-testid="local-model-pack-card">
      <div className="px-row-between">
        <strong className="px-label">Opt-In Local Model Pack &amp; CPU Embeddings</strong>
        <PixelButton
          variant={ButtonVariant.Ghost}
          disabled={loading || busyKey !== null}
          onClick={() => void loadInventory()}
        >
          <span>Refresh</span>
        </PixelButton>
      </div>
      <details>
        <summary className="px-muted" style={{ cursor: "pointer" }}>Technical details</summary>
        <div className="px-muted">
          SHA-256 verified local model packs and CPU embeddings (ADR-040 D2).
        </div>
      </details>

      <div className="px-muted" data-testid="local-model-pack-default-notice">
        NEAR AI stays default with slots disabled — local packs are opt-in only, verified by reviewed SHA-256 manifests, with zero silent fallback to NEAR AI.
      </div>

      {error ? (
        <div className="px-row-between" role="alert" data-testid="local-model-pack-error">
          <span className="px-muted">{error}</span>
          <PixelButton
            variant={ButtonVariant.Secondary}
            disabled={busyKey !== null}
            onClick={() => void loadInventory()}
          >
            <span>Retry</span>
          </PixelButton>
        </div>
      ) : null}

      {notice ? (
        <div className="px-muted" role="status" data-testid="local-model-pack-notice">
          {notice}
        </div>
      ) : null}

      {loading && !inventory ? (
        <div className="px-muted">Checking local model packs on disk (zero network probing)...</div>
      ) : null}

      {inventory ? (
        <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
          <section aria-label="Local llama.cpp Model Packs" style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
            <div className="px-row-between">
              <strong className="px-label">Local Model Pack (llama.cpp on 127.0.0.1)</strong>
              <PixelBadge tone={BadgeTone.Ready}>Zero custom kernels</PixelBadge>
            </div>

            {inventory.packs.map((pack) => {
              const isTampered = pack.status === LocalPackStatus.Tampered;
              const isRunning = pack.status === LocalPackStatus.Running;
              const isUninstalled = pack.status === LocalPackStatus.Uninstalled;
              const isUnpinned = pack.pin_status === ManifestPinStatus.PendingReview;
              const consented = Boolean(packConsents[pack.pack_id]);
              return (
                <PixelFrame
                  key={pack.pack_id}
                  variant={isTampered ? FrameVariant.Alert : FrameVariant.Recessed}
                  className="px-card"
                  data-testid={`local-pack-item-${pack.pack_id}`}
                >
                  <div className="px-row-between">
                    <span className="px-label">{pack.display_name}</span>
                    <div className="px-row-gap">
                      {isUnpinned ? (
                        <PixelBadge tone={BadgeTone.NeedsYou}>Awaiting reviewed SHA-256 pin</PixelBadge>
                      ) : null}
                      <PixelBadge tone={statusBadgeTone(pack.status)}>{statusLabel(pack.status)}</PixelBadge>
                    </div>
                  </div>
                  <div className="px-muted">
                    Bind: {pack.bind_host}:{pack.active_port ?? pack.default_port} · Context: {pack.context_length} · Binary SHA-256: {shortDigest(pack.binary_sha256)}
                  </div>
                  {pack.endpoint_url ? (
                    <div className="px-muted">Loopback endpoint: {pack.endpoint_url}</div>
                  ) : null}
                  {isTampered ? (
                    <div
                      className="px-muted"
                      role="alert"
                      data-testid={`local-pack-tampered-${pack.pack_id}`}
                    >
                      TAMPERED / Integrity Error: {pack.error_code ?? "local_asset_tampered"}
                      {pack.error_message ? ` — ${pack.error_message}` : " — Launch blocked fail-closed."}
                    </div>
                  ) : null}
                  {pack.status === LocalPackStatus.Error && pack.error_message ? (
                    <div className="px-muted" role="alert">
                      Blocked: {pack.error_message}
                    </div>
                  ) : null}
                  {isUninstalled ? (
                    <label className="px-row-gap">
                      <input
                        type="checkbox"
                        aria-label={`Consent to install local model pack ${pack.pack_id}`}
                        checked={consented}
                        disabled={isUnpinned || busyKey !== null}
                        onChange={(e) =>
                          setPackConsents((prev) => ({ ...prev, [pack.pack_id]: e.target.checked }))
                        }
                      />
                      <span className="px-muted">
                        I explicitly opt in to download and SHA-256 verify {pack.display_name} from allowlisted HTTPS origins (zero ambient credentials).
                      </span>
                    </label>
                  ) : null}
                  <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                    {isUninstalled ? (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={isUnpinned || !consented || busyKey !== null}
                        onClick={() =>
                          void mutateAsset(
                            `install:${pack.pack_id}`,
                            `/api/model-fabric/local-packs/${encodeURIComponent(pack.pack_id)}/install`,
                            `Installed ${pack.display_name}.`,
                            { consent_acknowledged: true },
                            () => setPackConsents((prev) => ({ ...prev, [pack.pack_id]: false })),
                          )
                        }
                      >
                        <span>Install Pack</span>
                      </PixelButton>
                    ) : null}
                    {(pack.status === LocalPackStatus.InstalledStopped || pack.status === LocalPackStatus.Error) ? (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={isUnpinned || busyKey !== null}
                        onClick={() =>
                          void mutateAsset(
                            `start:${pack.pack_id}`,
                            `/api/model-fabric/local-packs/${encodeURIComponent(pack.pack_id)}/start`,
                            `Started ${pack.display_name} on 127.0.0.1.`,
                            {},
                          )
                        }
                      >
                        <span>Start Server</span>
                      </PixelButton>
                    ) : null}
                    {isRunning ? (
                      <PixelButton
                        variant={ButtonVariant.Secondary}
                        disabled={busyKey !== null}
                        onClick={() =>
                          void mutateAsset(
                            `stop:${pack.pack_id}`,
                            `/api/model-fabric/local-packs/${encodeURIComponent(pack.pack_id)}/stop`,
                            `Stopped ${pack.display_name}.`,
                          )
                        }
                      >
                        <span>Stop Server</span>
                      </PixelButton>
                    ) : null}
                    {!isUninstalled ? (
                      <PixelButton
                        variant={ButtonVariant.Danger}
                        disabled={busyKey !== null}
                        onClick={() =>
                          void mutateAsset(
                            `uninstall:${pack.pack_id}`,
                            `/api/model-fabric/local-packs/${encodeURIComponent(pack.pack_id)}/uninstall`,
                            `Uninstalled ${pack.display_name}.`,
                          )
                        }
                      >
                        <span>{isTampered ? "Uninstall Corrupted Pack" : "Uninstall Pack"}</span>
                      </PixelButton>
                    ) : null}
                  </div>
                </PixelFrame>
              );
            })}
          </section>

          <section aria-label="Local CPU ONNX Embeddings" style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
            <div className="px-row-between">
              <strong className="px-label">Local CPU ONNX Embeddings (local_onnx)</strong>
              <PixelBadge tone={BadgeTone.Ready}>0 MiB VRAM (CPU only)</PixelBadge>
            </div>
            <div className="px-muted" data-testid="local-onnx-fallback-notice">
              Clean lexical FTS5 fallback when uninstalled or disabled — zero external network egress and zero silent fallback to NEAR AI.
            </div>

            {inventory.local_onnx_bundles.map((bundle) => {
              const isTampered = bundle.status === LocalPackStatus.Tampered;
              const isUninstalled = bundle.status === LocalPackStatus.Uninstalled;
              const isUnpinned = bundle.pin_status === ManifestPinStatus.PendingReview;
              const consented = Boolean(onnxConsents[bundle.model_id]);
              const encodedModelPath = encodePathSegments(bundle.model_id);
              return (
                <PixelFrame
                  key={bundle.model_id}
                  variant={isTampered ? FrameVariant.Alert : FrameVariant.Recessed}
                  className="px-card"
                  data-testid={`local-onnx-item-${bundle.bundle_slug}`}
                >
                  <div className="px-row-between">
                    <span className="px-label">{bundle.display_name}</span>
                    <div className="px-row-gap">
                      <PixelBadge tone={BadgeTone.Off}>{bundle.vram_mib} MiB VRAM</PixelBadge>
                      {isUnpinned ? (
                        <PixelBadge tone={BadgeTone.NeedsYou}>Awaiting reviewed SHA-256 pin</PixelBadge>
                      ) : null}
                      <PixelBadge tone={statusBadgeTone(bundle.status)}>{statusLabel(bundle.status)}</PixelBadge>
                    </div>
                  </div>
                  <div className="px-muted">
                    Model: {bundle.model_id} · {bundle.dimension}-dim · License: {bundle.license_id} · Bundle SHA-256: {shortDigest(bundle.bundle_sha256)}
                  </div>
                  {isTampered ? (
                    <div
                      className="px-muted"
                      role="alert"
                      data-testid={`local-onnx-tampered-${bundle.bundle_slug}`}
                    >
                      TAMPERED / Integrity Error: {bundle.error_code ?? "local_asset_tampered"}
                      {bundle.error_message ? ` — ${bundle.error_message}` : " — Bundle blocked fail-closed (never treated as uninstalled)."}
                    </div>
                  ) : null}
                  {isUninstalled ? (
                    <label className="px-row-gap">
                      <input
                        type="checkbox"
                        aria-label={`Consent to install local ONNX bundle ${bundle.model_id}`}
                        checked={consented}
                        disabled={isUnpinned || busyKey !== null}
                        onChange={(e) =>
                          setOnnxConsents((prev) => ({ ...prev, [bundle.model_id]: e.target.checked }))
                        }
                      />
                      <span className="px-muted">
                        I explicitly opt in to download and SHA-256 verify {bundle.display_name}.
                      </span>
                    </label>
                  ) : null}
                  <div className="px-row-gap" style={{ flexWrap: "wrap" }}>
                    {isUninstalled ? (
                      <PixelButton
                        variant={ButtonVariant.Primary}
                        disabled={isUnpinned || !consented || busyKey !== null}
                        onClick={() =>
                          void mutateAsset(
                            `onnx-install:${bundle.model_id}`,
                            `/api/model-fabric/local-onnx/${encodedModelPath}/install`,
                            `Installed ${bundle.display_name}.`,
                            { consent_acknowledged: true },
                            () => setOnnxConsents((prev) => ({ ...prev, [bundle.model_id]: false })),
                          )
                        }
                      >
                        <span>Install Bundle</span>
                      </PixelButton>
                    ) : (
                      <PixelButton
                        variant={ButtonVariant.Danger}
                        disabled={busyKey !== null}
                        onClick={() =>
                          void mutateAsset(
                            `onnx-uninstall:${bundle.model_id}`,
                            `/api/model-fabric/local-onnx/${encodedModelPath}/uninstall`,
                            `Uninstalled ${bundle.display_name}.`,
                          )
                        }
                      >
                        <span>{isTampered ? "Uninstall Corrupted Bundle" : "Uninstall Bundle"}</span>
                      </PixelButton>
                    )}
                  </div>
                </PixelFrame>
              );
            })}
          </section>
        </div>
      ) : null}
    </PixelFrame>
  );
}

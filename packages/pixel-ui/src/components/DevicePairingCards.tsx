import { useEffect, useRef, useState } from "react";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
} from "../types";
import { type SeraphHostBridge } from "../runtime/hostBridge";
import { QrCodeSvg, encodePairingUrl } from "../lib/qrSvg";
import { PixelBadge, PixelButton, PixelFrame, PixelIcon } from "./primitives";

interface FreshDesktopPairing {
  pairing_id: string;
  device_id: string;
  label?: string;
  credential: string;
}

interface FreshPhonePairing {
  pairing_id: string;
  label?: string;
  credential: string;
  origin: string;
}

export interface DevicePairingCardsProps {
  bridge: SeraphHostBridge;
  mobileLocked?: boolean | null;
  onPaired?: () => void;
}

function parseSafeHttpsOrigin(raw?: string | null): string | null {
  const value = (raw ?? "").trim();
  if (!value) return null;
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    if (!parsed.hostname || parsed.hostname === "tauri.localhost") return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

async function readPairingError(resp: Response, fallback: string): Promise<string> {
  try {
    const body = (await resp.json()) as { detail?: unknown; message?: unknown };
    if (typeof body.detail === "string" && body.detail.trim()) return body.detail.trim();
    if (typeof body.message === "string" && body.message.trim()) return body.message.trim();
    if (body.detail && typeof body.detail === "object") {
      const code = (body.detail as { code?: unknown }).code;
      if (typeof code === "string" && code.trim()) return `${fallback} (${code.trim()})`;
    }
  } catch {
    // Ignore non-JSON error responses.
  }
  return `${fallback} (HTTP ${resp.status})`;
}

export function DevicePairingCards({
  bridge,
  mobileLocked = false,
  onPaired,
}: DevicePairingCardsProps) {
  const [nodeLabel, setNodeLabel] = useState("Mac");
  const [phoneLabel, setPhoneLabel] = useState("iPhone");
  const [freshNode, setFreshNode] = useState<FreshDesktopPairing | null>(null);
  const [freshPhone, setFreshPhone] = useState<FreshPhonePairing | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const blurGenRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    const clearSecrets = () => {
      blurGenRef.current += 1;
      setFreshNode(null);
      setFreshPhone(null);
      setCopiedKey(null);
    };
    window.addEventListener("blur", clearSecrets);
    return () => {
      mountedRef.current = false;
      blurGenRef.current += 1;
      window.removeEventListener("blur", clearSecrets);
    };
  }, []);

  if (mobileLocked !== false) {
    return null;
  }

  const resolvePairingOrigin = async (): Promise<string> => {
    if (bridge.getEdgeStatus) {
      try {
        const edge = await bridge.getEdgeStatus();
        const safe = parseSafeHttpsOrigin(edge?.backendOrigin);
        if (safe) return safe;
      } catch {
        // Fallback to window origin below.
      }
    }
    if (typeof window !== "undefined" && window.location?.origin) {
      const safe = parseSafeHttpsOrigin(window.location.origin);
      if (safe) return safe;
    }
    return "";
  };

  const handlePairNode = async () => {
    const startBlurGen = blurGenRef.current;
    setBusyKey("node");
    setError(null);
    setFreshNode(null);
    setCopiedKey(null);
    try {
      const resp = await bridge.apiFetch("/api/nodes/pairings/desktop-daemon", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: nodeLabel.trim() || "Mac" }),
      });
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setError(await readPairingError(resp, "Could not create Mac / Linux node pairing"));
        return;
      }
      const data = (await resp.json()) as Partial<FreshDesktopPairing>;
      if (!mountedRef.current) return;
      if (!data.credential || !data.pairing_id || !data.device_id) {
        setError("Pairing response was incomplete. Retry to generate a new credential.");
        return;
      }
      onPaired?.();
      if (blurGenRef.current !== startBlurGen) {
        return;
      }
      setFreshNode({
        pairing_id: data.pairing_id,
        device_id: data.device_id,
        label: data.label ?? (nodeLabel.trim() || "Mac"),
        credential: data.credential,
      });
    } catch {
      if (mountedRef.current) {
        setError("Could not create Mac / Linux node pairing due to a network error.");
      }
    } finally {
      if (mountedRef.current) setBusyKey(null);
    }
  };

  const handlePairPhone = async () => {
    const startBlurGen = blurGenRef.current;
    setBusyKey("phone");
    setError(null);
    setFreshPhone(null);
    setCopiedKey(null);
    try {
      const origin = await resolvePairingOrigin();
      if (!mountedRef.current) return;
      if (!origin) {
        setError("An HTTPS Seraph host origin is required to pair an iPhone.");
        return;
      }
      const resp = await bridge.apiFetch("/api/nodes/pairings/coach-phone", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: phoneLabel.trim() || "iPhone" }),
      });
      if (!mountedRef.current) return;
      if (!resp.ok) {
        setError(await readPairingError(resp, "Could not create iPhone pairing"));
        return;
      }
      const data = (await resp.json()) as { pairing_id?: string; label?: string; credential?: string };
      if (!mountedRef.current) return;
      if (!data.credential || !data.pairing_id) {
        setError("iPhone pairing response was incomplete. Retry to generate a new code.");
        return;
      }
      onPaired?.();
      if (blurGenRef.current !== startBlurGen) {
        return;
      }
      setFreshPhone({
        pairing_id: data.pairing_id,
        label: data.label ?? (phoneLabel.trim() || "iPhone"),
        credential: data.credential,
        origin,
      });
    } catch {
      if (mountedRef.current) {
        setError("Could not create iPhone pairing due to a network error.");
      }
    } finally {
      if (mountedRef.current) setBusyKey(null);
    }
  };

  const copyText = async (key: string, value: string) => {
    try {
      if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
        setCopiedKey(key);
      } else {
        setError("Clipboard unavailable. Copy the credential manually.");
      }
    } catch {
      setError("Could not copy to clipboard.");
    }
  };

  const safePhoneOrigin = freshPhone ? parseSafeHttpsOrigin(freshPhone.origin) : null;
  const phoneCodeJson =
    freshPhone && safePhoneOrigin
      ? JSON.stringify({
          origin: safePhoneOrigin,
          pairing_id: freshPhone.pairing_id,
          credential: freshPhone.credential,
        })
      : null;

  return (
    <div className="px-sidebar-stack" data-testid="device-pairing-cards">
      <div className="px-label">Pair New Device</div>
      {error ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-editor-card">
          <div className="px-muted" role="alert" data-testid="device-pairing-error">
            {error}
          </div>
        </PixelFrame>
      ) : null}

      <div className="px-editor-grid">
        {/* Pair Mac / Linux Node */}
        <PixelFrame className="px-editor-card" data-testid="pair-desktop-node-card">
          <div className="px-row-between">
            <strong>Pair Mac / Linux Node</strong>
            <PixelBadge tone={BadgeTone.Working}>Daemon</PixelBadge>
          </div>
          <div className="px-muted">
            Generate a one-time pairing credential for a Mac or Linux desktop node.
          </div>
          <label className="px-form-row">
            <span className="px-muted">Node label</span>
            <input
              className="px-input"
              aria-label="Node Pairing Label"
              value={nodeLabel}
              disabled={busyKey !== null}
              onChange={(e) => setNodeLabel(e.target.value)}
            />
          </label>
          <div className="px-row-gap">
            <PixelButton
              variant={ButtonVariant.Primary}
              disabled={busyKey !== null}
              onClick={() => void handlePairNode()}
            >
              <PixelIcon name={PixelIconName.Plus} />
              <span>{busyKey === "node" ? "Creating…" : "Pair Mac / Linux Node"}</span>
            </PixelButton>
          </div>

          {freshNode ? (
            <PixelFrame variant={FrameVariant.Gold} className="px-editor-card" data-testid="fresh-node-pairing">
              <div className="px-sidebar-stack" role="status">
                <strong>One-time node credential</strong>
                <div className="px-muted">
                  Device: <code>{freshNode.device_id}</code> · Pairing: <code>{freshNode.pairing_id}</code>
                </div>
                <code data-testid="fresh-node-credential">{freshNode.credential}</code>
                <div className="px-muted">Hides automatically when this window loses focus.</div>
                <div className="px-row-gap">
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    onClick={() => void copyText("node", freshNode.credential)}
                  >
                    <span>{copiedKey === "node" ? "Copied" : "Copy Credential"}</span>
                  </PixelButton>
                  <PixelButton
                    variant={ButtonVariant.Ghost}
                    onClick={() => setFreshNode(null)}
                  >
                    <span>Hide</span>
                  </PixelButton>
                </div>
              </div>
            </PixelFrame>
          ) : null}
        </PixelFrame>

        {/* Pair iPhone */}
        <PixelFrame className="px-editor-card" data-testid="pair-iphone-card">
          <div className="px-row-between">
            <strong>Pair iPhone</strong>
            <PixelBadge tone={BadgeTone.Working}>Mobile</PixelBadge>
          </div>
          <div className="px-muted">
            Generate a one-time QR and pairing code for Seraph on iPhone.
          </div>
          <label className="px-form-row">
            <span className="px-muted">iPhone label</span>
            <input
              className="px-input"
              aria-label="iPhone Pairing Label"
              value={phoneLabel}
              disabled={busyKey !== null}
              onChange={(e) => setPhoneLabel(e.target.value)}
            />
          </label>
          <div className="px-row-gap">
            <PixelButton
              variant={ButtonVariant.Primary}
              disabled={busyKey !== null}
              onClick={() => void handlePairPhone()}
            >
              <PixelIcon name={PixelIconName.Plus} />
              <span>{busyKey === "phone" ? "Creating…" : "Pair iPhone"}</span>
            </PixelButton>
          </div>

          {freshPhone && phoneCodeJson ? (
            <PixelFrame variant={FrameVariant.Gold} className="px-editor-card" data-testid="fresh-iphone-pairing">
              <div className="px-sidebar-stack" role="status">
                <strong>One-time iPhone pairing code</strong>
                {parseSafeHttpsOrigin(freshPhone.origin) ? (
                  <QrCodeSvg
                    value={encodePairingUrl({
                      origin: freshPhone.origin,
                      pairing_id: freshPhone.pairing_id,
                      credential: freshPhone.credential,
                    })}
                    size={160}
                    label="iPhone Pairing QR Code"
                  />
                ) : null}
                <code data-testid="fresh-iphone-code">{phoneCodeJson}</code>
                <div className="px-muted">Treat this like a password. Hides automatically when this window loses focus.</div>
                <div className="px-row-gap">
                  <PixelButton
                    variant={ButtonVariant.Secondary}
                    onClick={() => void copyText("phone", phoneCodeJson)}
                  >
                    <span>{copiedKey === "phone" ? "Copied" : "Copy Pairing Code"}</span>
                  </PixelButton>
                  <PixelButton
                    variant={ButtonVariant.Ghost}
                    onClick={() => setFreshPhone(null)}
                  >
                    <span>Hide</span>
                  </PixelButton>
                </div>
              </div>
            </PixelFrame>
          ) : null}
        </PixelFrame>
      </div>
    </div>
  );
}

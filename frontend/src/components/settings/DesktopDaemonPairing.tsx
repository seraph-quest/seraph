import { useEffect, useRef, useState } from "react";
import { API_URL, resolveApiUrl } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { SettingsRow, settingsActionClass, settingsLinkClass, type SettingsTone } from "./settingsLayout";

type PairedMac = {
  device_id: string;
  pairing_id: string;
  label?: string;
  paired_at?: string;
  revoked?: boolean;
};

type FreshDesktopPairing = PairedMac & {
  credential: string;
};

const LIST_PATH = "/api/nodes/pairings/desktop-daemon";
const REVOKE_PATH = "/api/nodes/pairings/desktop-daemon/revoke";
const TAILSCALE_LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;

export function shellQuote(value: string): string {
  return `'${value.replace(/'/g, "'\\''")}'`;
}

export function desktopDaemonOrigin(): string | null {
  if (typeof window === "undefined") {
    return null;
  }
  let parsed: URL;
  try {
    parsed = new URL(window.location.href);
  } catch {
    return null;
  }
  const hostname = parsed.hostname.replace(/\.$/, "").toLowerCase();
  const normalizedOrigin = `${parsed.protocol}//${hostname}${parsed.port ? `:${parsed.port}` : ""}`;
  if (
    hostname === "localhost" ||
    hostname === "127.0.0.1" ||
    hostname === "[::1]" ||
    hostname === "::1"
  ) {
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return null;
    }
    return resolveApiUrl(parsed) || normalizedOrigin;
  }
  if (parsed.protocol !== "https:") {
    return null;
  }
  const labels = hostname.split(".");
  if (
    labels.length < 4 ||
    labels[labels.length - 2] !== "ts" ||
    labels[labels.length - 1] !== "net" ||
    labels.some((label) => !TAILSCALE_LABEL_RE.test(label))
  ) {
    return null;
  }
  return normalizedOrigin;
}

export function buildSetupCommand(origin: string, pairing: FreshDesktopPairing): string {
  return [
    `mkdir -p ~/.seraph && printf '%s' ${shellQuote(pairing.credential)} > ~/.seraph/edge-credential && chmod 600 ~/.seraph/edge-credential`,
    `SERAPH_EDGE_DEVICE_ID=${shellQuote(pairing.device_id)} SERAPH_EDGE_PAIRING_ID=${shellQuote(pairing.pairing_id)} SERAPH_EDGE_CREDENTIAL_FILE="$HOME/.seraph/edge-credential" ./daemon/run.sh --url ${shellQuote(origin)} --ocr --verbose`,
  ].join("\n");
}

function errorMessage(body: unknown, fallback: string): string {
  if (typeof body === "object" && body !== null && "detail" in body) {
    const detail = (body as { detail?: unknown }).detail;
    if (typeof detail === "string" && detail) return detail;
    if (typeof detail === "object" && detail !== null && "code" in detail) {
      const code = (detail as { code?: unknown }).code;
      if (typeof code === "string" && code) return code;
    }
  }
  return fallback;
}

export function DesktopDaemonPairing({ ownerSessionId }: { ownerSessionId?: string }) {
  const [pairings, setPairings] = useState<PairedMac[]>([]);
  const [fresh, setFresh] = useState<FreshDesktopPairing | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const generationRef = useRef(0);
  const origin = desktopDaemonOrigin();

  useEffect(() => {
    const generation = ++generationRef.current;
    const controller = new AbortController();
    setFresh(null);
    setCopied(false);
    setError(null);
    setLoaded(false);

    void (async () => {
      try {
        const res = await apiFetch(`${API_URL}${LIST_PATH}`, {
          cache: "no-store",
          signal: controller.signal,
        });
        if (generation !== generationRef.current) return;
        if (!res.ok) {
          setPairings([]);
          setLoaded(true);
          return;
        }
        const data = (await res.json()) as { pairings?: unknown };
        if (generation !== generationRef.current) return;
        setPairings(Array.isArray(data?.pairings) ? (data.pairings as PairedMac[]) : []);
        setLoaded(true);
      } catch {
        if (generation !== generationRef.current) return;
        setPairings([]);
        setLoaded(true);
      }
    })();

    return () => {
      controller.abort();
      generationRef.current += 1;
      setFresh(null);
    };
  }, [ownerSessionId]);

  useEffect(() => {
    if (!fresh) return undefined;
    const clear = () => {
      setFresh(null);
      setCopied(false);
    };
    window.addEventListener("blur", clear);
    return () => window.removeEventListener("blur", clear);
  }, [fresh]);

  async function pairMac() {
    if (!origin || !loaded) return;
    const generation = ++generationRef.current;
    setBusy(true);
    setFresh(null);
    setError(null);
    setCopied(false);
    try {
      const res = await apiFetch(`${API_URL}${LIST_PATH}`, {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: "Mac" }),
      });
      if (generation !== generationRef.current) return;
      const body = (await res.json()) as FreshDesktopPairing & { detail?: unknown };
      if (generation !== generationRef.current) return;
      if (!res.ok || !body.credential || !body.device_id || !body.pairing_id) {
        setError(errorMessage(body, "Could not create Mac pairing."));
        return;
      }
      setFresh(body);
      setPairings([
        {
          device_id: body.device_id,
          pairing_id: body.pairing_id,
          label: body.label ?? "Mac",
          paired_at: body.paired_at,
          revoked: false,
        },
      ]);
    } catch {
      if (generation !== generationRef.current) return;
      setError("Could not create Mac pairing.");
    } finally {
      if (generation === generationRef.current) {
        setBusy(false);
      }
    }
  }

  async function revokeMac(pairingId: string) {
    const generation = ++generationRef.current;
    setBusy(true);
    setError(null);
    setFresh(null);
    setCopied(false);
    try {
      const res = await apiFetch(`${API_URL}${REVOKE_PATH}`, {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pairing_id: pairingId }),
      });
      if (generation !== generationRef.current) return;
      if (!res.ok) {
        const body = await res.json().catch(() => null);
        if (generation !== generationRef.current) return;
        setError(errorMessage(body, "Could not revoke Mac pairing."));
        return;
      }
      setPairings((current) => current.filter((item) => item.pairing_id !== pairingId));
    } catch {
      if (generation !== generationRef.current) return;
      setError("Could not revoke Mac pairing.");
    } finally {
      if (generation === generationRef.current) {
        setBusy(false);
      }
    }
  }

  async function copyCommand() {
    if (!fresh || !origin) return;
    const command = buildSetupCommand(origin, fresh);
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
    } catch {
      setError("Could not copy to clipboard.");
    }
  }

  const activePairings = pairings.filter((item) => !item.revoked);
  const tone: SettingsTone = !origin
    ? "warn"
    : activePairings.length > 0
      ? "good"
      : "off";
  const status = !loaded
    ? "Checking…"
    : !origin
      ? "Open Seraph over Tailscale HTTPS (or localhost) to pair a Mac."
      : activePairings.length > 0
        ? "Paired. Window activity and screen capture can upload from your Mac."
        : "No Mac paired yet.";
  const command = fresh && origin ? buildSetupCommand(origin, fresh) : null;

  return (
    <SettingsRow
      label="Mac desktop app"
      status={status}
      detail="One click creates your Mac setup command. Your Mac stays paired until you revoke it here."
      tone={tone}
      action={
        <button
          type="button"
          className={settingsActionClass}
          disabled={!loaded || busy || !origin}
          onClick={() => void pairMac()}
        >
          {activePairings.length > 0 ? "Re-pair Mac" : "Pair a Mac"}
        </button>
      }
    >
      {error && (
        <p role="alert" className="ui-muted m-0 mt-2 text-rose-400">
          {error}
        </p>
      )}
      {command && (
        <div className="mt-3 flex flex-col gap-2">
          <p className="ui-muted m-0">
            Run this once in Terminal inside your <code>seraph</code> folder on your Mac. The secret disappears when this window loses focus.
          </p>
          <textarea
            aria-label="Mac setup command"
            readOnly
            autoComplete="off"
            spellCheck={false}
            rows={4}
            value={command}
            className="w-full rounded border border-white/15 bg-black/30 p-2 font-mono text-xs text-slate-100"
          />
          <div className="flex flex-wrap gap-2">
            <button
              type="button"
              className={settingsActionClass}
              onClick={() => void copyCommand()}
            >
              {copied ? "Copied" : "Copy setup command"}
            </button>
            <button
              type="button"
              className={settingsLinkClass}
              onClick={() => {
                setFresh(null);
                setCopied(false);
              }}
            >
              Hide command
            </button>
          </div>
        </div>
      )}
      {activePairings.length > 0 && (
        <ul className="mt-2 flex flex-col gap-1.5 border-t border-white/10 pt-2">
          {activePairings.map((item) => (
            <li key={item.pairing_id} className="flex items-center justify-between gap-2 text-xs">
              <span className="min-w-0 truncate">
                {item.label || "Mac"} <span className="ui-muted">({item.device_id})</span>
              </span>
              <button
                type="button"
                className={settingsLinkClass}
                disabled={busy}
                onClick={() => void revokeMac(item.pairing_id)}
              >
                Revoke
              </button>
            </li>
          ))}
        </ul>
      )}
    </SettingsRow>
  );
}

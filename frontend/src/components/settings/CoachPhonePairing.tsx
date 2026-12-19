import { useEffect, useRef, useState } from "react";
import { QrCodeSvg, encodePairingUrl } from "@seraph/pixel-ui";
import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { SettingsRow, settingsActionClass, settingsLinkClass } from "./settingsLayout";

interface PhonePairing { pairing_id: string; label: string; revoked: boolean }
interface NewPhonePairing extends PhonePairing { credential: string }

const pairingsPath = "/api/nodes/pairings/coach-phone";
const tailnetOrigin = /^https:\/\/[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+\.ts\.net$/i;

async function request<T>(path: string, method: "GET" | "POST" = "GET", data?: object): Promise<T> {
  const response = await apiFetch(`${API_URL}${path}`, {
    method,
    cache: "no-store",
    ...(data ? { headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) } : {}),
  });
  if (!response.ok) throw new Error("Seraph could not update phone pairing. Refresh and try again.");
  return response.json() as Promise<T>;
}

export function CoachPhonePairing({ ownerSessionId }: { ownerSessionId: string }) {
  const [active, setActive] = useState(false);
  const [pairs, setPairs] = useState<PhonePairing[]>([]);
  const [code, setCode] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const codeGeneration = useRef(0);

  useEffect(() => {
    const current = ++generation.current;
    ++codeGeneration.current;
    const controller = new AbortController();
    setActive(false);
    setPairs([]);
    setCode("");
    setError("");
    setBusy(false);
    void (async () => {
      try {
        const response = await apiFetch(`${API_URL}/api/runtime/status`, { signal: controller.signal });
        if (!response.ok) return;
        const status = await response.json() as { capability_runtime?: { seams?: Array<{ domain: string; state: string }> } };
        if (current !== generation.current || !status.capability_runtime?.seams?.some(
          seam => seam.domain === "seraph.coach.v1" && seam.state === "active",
        )) return;
        setActive(true);
        const snapshot = await request<{ pairings: PhonePairing[] }>(pairingsPath);
        if (current === generation.current) setPairs(snapshot.pairings);
      } catch {
        if (current === generation.current) setError("Could not load paired phones.");
      }
    })();
    const clear = () => {
      ++codeGeneration.current;
      setCode("");
    };
    window.addEventListener("blur", clear);
    return () => {
      controller.abort();
      ++generation.current;
      window.removeEventListener("blur", clear);
    };
  }, [ownerSessionId]);

  async function change(work: () => Promise<void>) {
    if (busy) return;
    const current = generation.current;
    setBusy(true);
    setCode("");
    setError("");
    try { await work(); }
    catch (failure) {
      if (current === generation.current) setError(failure instanceof Error ? failure.message : "Phone pairing failed.");
    } finally { if (current === generation.current) setBusy(false); }
  }

  if (!active) return null;
  const origin = window.location.origin;
  const canPair = tailnetOrigin.test(origin);
  const currentPairs = pairs.filter(pair => !pair.revoked);

  return <SettingsRow label="Coach on iPhone"
    status={currentPairs.length ? `${currentPairs.length} paired` : "No paired iPhones"}
    tone={currentPairs.length ? "good" : "off"}
    detail={canPair
      ? "Each pairing only allows private Coach requests. A paired iPhone stays paired until you revoke it here; signing out of this cockpit does not unpair it."
      : "Open this cockpit over its Tailscale HTTPS address to pair an iPhone."}
    action={<button type="button" className={settingsActionClass} disabled={busy || !canPair}
      onClick={() => void change(async () => {
        const current = generation.current;
        const currentCode = codeGeneration.current;
        const pair = await request<NewPhonePairing>(pairingsPath, "POST", { label: "iPhone" });
        if (current !== generation.current) return;
        const { credential, ...publicPairing } = pair;
        setPairs(previous => [...previous, publicPairing]);
        if (currentCode === codeGeneration.current) {
          setCode(JSON.stringify({ origin, pairing_id: pair.pairing_id, credential }));
        }
      })}>Pair an iPhone</button>}>
    {currentPairs.map(pair => <div key={pair.pairing_id} className="cockpit-settings-inline-row">
      <span>{pair.label}</span>
      <button type="button" className={settingsLinkClass} disabled={busy}
        onClick={() => void change(async () => {
          const current = generation.current;
          const revoked = await request<PhonePairing>(`${pairingsPath}/${encodeURIComponent(pair.pairing_id)}/revoke`, "POST");
          if (current === generation.current) setPairs(previous => previous.map(item => item.pairing_id === revoked.pairing_id ? revoked : item));
        })}>Revoke</button>
    </div>)}
    {code && (() => {
      let parsed: { origin: string; pairing_id: string; credential: string } | null = null;
      try {
        const candidate = JSON.parse(code) as { origin?: unknown; pairing_id?: unknown; credential?: unknown };
        if (
          typeof candidate.origin === "string"
          && typeof candidate.pairing_id === "string"
          && typeof candidate.credential === "string"
        ) {
          parsed = {
            origin: candidate.origin,
            pairing_id: candidate.pairing_id,
            credential: candidate.credential,
          };
        }
      } catch {
        parsed = null;
      }
      return (
        <div className="cockpit-settings-inline-row flex flex-col gap-2">
          {parsed ? (
            <div className="flex flex-col gap-2">
              <QrCodeSvg value={encodePairingUrl(parsed)} size={180} label="iPhone Pairing QR Code" />
              <p className="ui-muted">
                Scan with Seraph on your iPhone — treat this QR like a password; hides automatically if you leave this window.
              </p>
            </div>
          ) : null}
          <details>
            <summary className="ui-label cursor-pointer">Advanced: paste code manually</summary>
            <label className="ui-label flex flex-col gap-1 mt-2">
              One-time pairing code
              <textarea readOnly value={code} autoComplete="off" spellCheck={false} onFocus={event => event.currentTarget.select()} />
            </label>
            <p className="ui-muted">Paste this private code into Seraph Coach on your iPhone.</p>
          </details>
          <button type="button" className={settingsLinkClass} onClick={() => {
            ++codeGeneration.current;
            setCode("");
          }}>Hide code</button>
        </div>
      );
    })()}
    {error && <p role="alert">{error}</p>}
  </SettingsRow>;
}

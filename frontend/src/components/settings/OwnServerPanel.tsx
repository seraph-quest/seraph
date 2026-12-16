import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  OWN_SERVER_IMPLEMENTED_SLOTS, OWN_SERVER_LIMITS, OWN_SERVER_SLOTS, OWN_SERVER_TEST_MAX_SECONDS, OWN_SERVER_WORDED_CODES,
  isConfigurationUnreadable, ownServerCodeText, ownServerErrorCode, ownServerSavePayload, ownServerSlotLabelFrom,
} from "../../lib/modelFabric";
import type {
  ModelFabricSettingsStatus, OwnServerCheckResult, OwnServerProviderChoice, OwnServerSetupStatus, OwnServerSlotFields,
  OwnServerSlotName, OwnServerTestCapability, OwnServerTestResult,
} from "../../lib/modelFabric";
import { CLIENT_STOPPED_WAITING, OwnServerRequestError, postOwnServerCheck, postOwnServerTest } from "../../lib/ownServerActions";
import { OWN_SERVER_CONSENT_CODES, isOwnServerRoute } from "./ModelCard";
import type { ChatRouteReadiness } from "./ModelCard";
import { OwnServerEmbeddingIndex } from "./OwnServerEmbeddingIndex";
import { SettingsRow, settingsActionClass, settingsLinkClass } from "./settingsLayout";
import type { SettingsTone } from "./settingsLayout";

/**
 * Settings → Model, "Where models run" (ADR-040, #1452 PR 3 and PR 4). Per
 * slot (text, screenshots, memory search), NEAR AI or Your own server. The
 * address, key and "Check server" are shared; each slot on the own server has
 * its own editor, its own honest label and its own consent tick, bound to that
 * slot's exact inputs. Nothing is saved until the operator clicks Save, no tick
 * is ever pre-ticked, and the server is contacted only by "Check server",
 * "Test" and a re-index the operator starts.
 */

export const OWN_SERVER_PANEL_ID = "settings-own-server";

/** Bring the panel into view (the Model card's "server settings" buttons). */
export function scrollToOwnServerPanel(): void {
  document.getElementById(OWN_SERVER_PANEL_ID)?.scrollIntoView?.({ block: "start" });
}

const SLOT_DEFAULTS: Record<OwnServerSlotName, { maxInput: number; maxOutput: number; timeout: number }> = {
  text: { maxInput: 32768, maxOutput: 2048, timeout: OWN_SERVER_LIMITS.defaultTimeoutSeconds },
  vision: { maxInput: 16384, maxOutput: 2048, timeout: OWN_SERVER_LIMITS.defaultTimeoutSeconds },
  embedding: { maxInput: 8192, maxOutput: 1, timeout: OWN_SERVER_LIMITS.defaultTimeoutSeconds },
};
const SLOT_TITLES: Record<OwnServerSlotName, string> = { text: "Text", vision: "Screenshots", embedding: "Memory search" };
/** What the slot sends, in the honest label's words. */
const SLOT_DATA: Record<OwnServerSlotName, string> = { text: "text", vision: "screenshots", embedding: "memory text" };
/** The slot as buttons name it. */
const SLOT_USE: Record<OwnServerSlotName, string> = { text: "text", vision: "screenshots", embedding: "memory search" };
const SLOT_PURPOSE: Record<OwnServerSlotName, string> = {
  text: "chat, reports and other text requests",
  vision: "screenshot analysis: screenshots are sent to it to be described",
  embedding: "memory search: new memories and search queries are sent to it. Re-indexing existing memories is its own step, with its own OK",
};
const SLOT_MODEL_LABEL: Record<OwnServerSlotName, string> = {
  text: "Text model on your server", vision: "Screenshot model on your server", embedding: "Memory search model on your server",
};
const SLOT_MODEL_TITLE: Record<OwnServerSlotName, string> = { text: "Text model", vision: "Screenshot model", embedding: "Embedding model" };
const SLOT_TEST_SENDS: Record<OwnServerSlotName, string> = {
  text: "Sends one real request with fixed text (none of your data)",
  vision: "Sends one real request with a tiny fixed image (none of your screenshots)",
  embedding: "Sends one fixed sentence (none of your memories) and reports the size of the vectors that come back. Memory search needs one passing Test, and another after the model or server changes. It goes",
};
const SLOT_BACK_TO_NEAR: Record<OwnServerSlotName, string> = {
  text: "Text goes back to NEAR AI. Your NEAR chat setup is kept, but it needs your OK again in the Model card.",
  vision: "Screenshots go back to NEAR AI. Screenshot analysis on NEAR has its own setup and OK under Screenshot analysis.",
  embedding: "Memory search goes back to NEAR AI. Vectors from your own server are never mixed with NEAR's; memory search matches words, not meaning, until a NEAR index is complete.",
};
/** Reasons that only a passing embedding Test clears; Test is offered while one of them is the slot's reason. */
export const OWN_SERVER_EMBEDDING_TEST_CODES: ReadonlySet<string> = new Set(["own_server_embedding_test_required"]);
const inputClass = "min-w-0 border border-retro-text/20 bg-retro-bg px-1 py-0.5 text-[10px] text-retro-text disabled:opacity-40";
export const OWN_SERVER_TIMEOUT_NOTE = "Up to 600 seconds. While a slow model loads, it holds Seraph's one shared inference slot, so every other request, NEAR chat included, waits behind it. Use Test to load the model before you rely on it.";
export const OWN_SERVER_ADDRESS_NOTE = "Only a server on this computer, your local network or Tailscale. If this computer moves between networks, use https or a Tailscale name: a private address can belong to another machine on another network.";

/** Test ids and field ids keep their PR 3 names for text. */
function slotId(name: OwnServerSlotName, suffix: string): string {
  return name === "text" ? `own-server-${suffix}` : `own-server-${name}-${suffix}`;
}

/** "Max input tokens" for text, "Screenshots: max input tokens" for the other slots. */
function fieldLabel(name: OwnServerSlotName, text: string): string {
  return name === "text" ? text.charAt(0).toUpperCase() + text.slice(1) : `${SLOT_TITLES[name]}: ${text}`;
}

function listOf(words: string[]): string {
  return words.length <= 1 ? words.join("") : `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

function hostOf(url: string): string | null {
  try { return new URL(url).hostname.replace(/^\[|\]$/g, "") || null; } catch { return null; }
}

function intField(value: string, max: number): number | null {
  if (!/^\d+$/.test(value.trim())) return null;
  const number = Number(value.trim());
  return Number.isSafeInteger(number) && number >= 1 && number <= max ? number : null;
}

function timeoutField(value: string): number | null {
  if (!/^\d+(\.\d+)?$/.test(value.trim())) return null;
  const number = Number(value.trim());
  return number >= OWN_SERVER_LIMITS.minTimeoutSeconds && number <= OWN_SERVER_LIMITS.maxTimeoutSeconds ? number : null;
}

/** Empty is "not set"; undefined is invalid. */
function temperatureField(value: string): number | null | undefined {
  if (value.trim() === "") return null;
  if (!/^\d+(\.\d+)?$/.test(value.trim())) return undefined;
  const number = Number(value.trim());
  return number <= OWN_SERVER_LIMITS.maxTemperature ? number : undefined;
}

/** Plain text for a failed own-server request. */
export function ownServerFailureText(reason: unknown, host: string | null): string {
  if (reason instanceof OwnServerRequestError) {
    if (reason.code === CLIENT_STOPPED_WAITING) return "Seraph stopped waiting; the server may still be working.";
    if (reason.status === null) return "Seraph's backend did not answer. Nothing was changed; try again.";
    if (reason.code && OWN_SERVER_WORDED_CODES.includes(reason.code)) return ownServerCodeText(reason.code, host);
    return reason.serverMessage ?? ownServerCodeText(reason.code, host);
  }
  const message = reason instanceof Error ? reason.message : String(reason ?? "");
  const code = ownServerErrorCode(message);
  return code ? ownServerCodeText(code, host) : `That did not finish: ${message.slice(0, 300) || "unknown error"}.`;
}

/** Whether two base URLs share scheme, host and port (a saved key belongs to exactly one). */
export function sameOrigin(a: string, b: string): boolean {
  try {
    const x = new URL(a), y = new URL(b);
    return x.protocol === y.protocol && x.hostname === y.hostname && x.port === y.port;
  } catch { return false; }
}

interface Props {
  settings: ModelFabricSettingsStatus | null;
  /** Last-known settings shown while fresh ones cannot be read; nothing can be saved. */
  stale: boolean;
  onSave: (payload: Record<string, unknown>) => Promise<ModelFabricSettingsStatus>;
  /** Publish settings returned by "Check server". */
  onSettings: (next: ModelFabricSettingsStatus) => void;
  onRefresh: () => Promise<void>;
  /** The chat route from /api/runtime/status, when it could be read. */
  route?: ChatRouteReadiness | null;
}

interface SessionCheck { input: string; result: OwnServerCheckResult }

export function OwnServerPanel({ settings, stale, onSave, onSettings, onRefresh, route = null }: Props) {
  const own = settings?.own_server ?? null;
  const revision = settings?.egress_revision;
  const savedProviders: Record<OwnServerSlotName, OwnServerProviderChoice> = {
    text: own?.slot_providers.text ?? "near_tee",
    vision: own?.slot_providers.vision ?? "near_tee",
    embedding: own?.slot_providers.embedding ?? "near_tee",
  };
  const savedProvider = savedProviders.text;
  const savedSlot = own?.slots.text ?? null;
  const savedUrl = own?.base_url ?? null;
  const unreadable = Boolean(settings?.own_server_metadata_unavailable
    || isConfigurationUnreadable(settings?.configuration_status));

  const [choices, setChoices] = useState<Record<OwnServerSlotName, OwnServerProviderChoice>>(savedProviders);
  const [url, setUrl] = useState(savedUrl ?? "");
  const [keyDraft, setKeyDraft] = useState("");
  const [replacingKey, setReplacingKey] = useState(false);
  const [check, setCheck] = useState<SessionCheck | null>(null);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  /** Finished actions: every consent tick includes it, so no tick outlives an action. */
  const [runs, setRuns] = useState(0);
  /** Checks and saves: a slot's last Test result is cleared when either happens. */
  const [resets, setResets] = useState(0);
  const [memoryOptionalOpen, setMemoryOptionalOpen] = useState(
    () => savedProviders.embedding === "own_server" || choices.embedding === "own_server",
  );
  useEffect(() => {
    if (savedProviders.embedding === "own_server" || choices.embedding === "own_server") {
      setMemoryOptionalOpen(true);
    }
  }, [savedProviders.embedding, choices.embedding]);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  // The form follows what the backend stored whenever that changes.
  useEffect(() => { setChoices(current => ({ ...current, text: savedProviders.text })); }, [savedProviders.text]);
  useEffect(() => { setChoices(current => ({ ...current, vision: savedProviders.vision })); }, [savedProviders.vision]);
  useEffect(() => { setChoices(current => ({ ...current, embedding: savedProviders.embedding })); }, [savedProviders.embedding]);
  useEffect(() => { setUrl(savedUrl ?? ""); }, [savedUrl]);

  const urlInput = url.trim();
  const checkCurrent = check !== null && check.input === urlInput ? check.result : null;
  /** The normalized address a save would store, or null when it still needs a check. */
  const target = checkCurrent ? checkCurrent.base_url : savedUrl !== null && urlInput === savedUrl ? savedUrl : null;
  const savedEndpoint = target !== null && target === savedUrl ? own?.endpoint ?? null : null;
  const models = checkCurrent ? checkCurrent.models : savedEndpoint?.models ?? [];
  const addressMoved = Boolean(!checkCurrent && savedEndpoint?.address_changed);
  const host = (target && hostOf(target)) ?? own?.host ?? hostOf(urlInput);
  /** The honest label for a slot at the address a save would store, or null. */
  const labelFor = (name: OwnServerSlotName): string | null => checkCurrent
    ? ownServerSlotLabelFrom(checkCurrent.label, checkCurrent.base_url, name)
    : target === savedUrl ? (own?.slots[name]?.label ?? ownServerSlotLabelFrom(own?.label, savedUrl, name)) : null;
  const addressChanges = target !== null && target !== savedUrl;
  const keyDropped = Boolean(addressChanges && savedUrl !== null && own?.credential_fingerprint && !keyDraft.trim()
    && !sameOrigin(savedUrl, target as string));
  const disabled = busy !== null || stale || unreadable || !Number.isSafeInteger(revision);
  const ownSlotsSaved = OWN_SERVER_SLOTS.filter(name => savedProviders[name] === "own_server");
  const storedSlots = OWN_SERVER_SLOTS.filter(name => own?.slots[name]);

  async function run(text: string, body: () => Promise<void>) {
    setBusy(text); setFailure(null);
    try { await body(); }
    catch (reason) { if (mounted.current) setFailure(ownServerFailureText(reason, host)); }
    finally {
      // Always re-read: the panel renders whatever the backend now says (a local read; the server is not contacted).
      try { await onRefresh(); } catch { /* the Model card shows its own metadata warning */ }
      if (mounted.current) { setBusy(null); setRuns(count => count + 1); }
    }
  }
  const runAction = (text: string, body: () => Promise<void>) => { void run(text, body); };

  function checkServer() {
    if (revision === undefined || (!urlInput && !savedUrl)) return;
    const input = urlInput;
    setCheckError(null); setResets(count => count + 1);
    void run("Checking your server…", async () => {
      try {
        const reply = await postOwnServerCheck(revision, input || undefined, keyDraft);
        if (reply.settings) onSettings(reply.settings);
        if (mounted.current) setCheck({ input: input || reply.check.base_url, result: reply.check });
        if (mounted.current && !input) setUrl(reply.check.base_url);
      } catch (reason) {
        if (mounted.current) { setCheck(null); setCheckError(ownServerFailureText(reason, hostOf(input) ?? host)); }
      }
    });
  }

  /** One slot per save; the tick is only ever the operator's own, from that slot's editor in this render. */
  function saveSlot(name: OwnServerSlotName, fields: OwnServerSlotFields, acknowledged: boolean) {
    if (revision === undefined || target === null) return;
    const payload = ownServerSavePayload({
      revision, base_url: addressChanges ? target : undefined, providers: { [name]: "own_server" },
      slots: { [name]: fields }, acknowledged, api_key: keyDraft,
    });
    void run("Saving…", async () => {
      try {
        await onSave(payload);
        if (mounted.current) { setCheck(null); setReplacingKey(false); setResets(count => count + 1); }
      } finally {
        // The key never stays in the page, saved or not.
        if (mounted.current) setKeyDraft("");
      }
    });
  }

  function switchToNear(name: OwnServerSlotName) {
    if (revision === undefined) return;
    void run(`Switching ${SLOT_USE[name]} to NEAR AI…`, async () => {
      await onSave(ownServerSavePayload({ revision, providers: { [name]: "near_tee" } }));
      if (mounted.current) setResets(count => count + 1);
    });
  }

  function removeKey() {
    if (revision === undefined) return;
    void run("Removing the key…", async () => {
      await onSave(ownServerSavePayload({ revision, clear_api_key: true }));
      if (mounted.current) { setKeyDraft(""); setReplacingKey(false); }
    });
  }

  // ---- what the panel says
  let tone: SettingsTone = "off";
  let status: string;
  let detail: ReactNode = null;
  const textReason = savedSlot?.reason_code ?? own?.reason_code ?? (settings?.egress_revoked ? "provider_policy_revoked" : null);
  const reasonText = (savedSlot?.reason_code ? savedSlot.reason_label : null) ?? (own?.reason_code ? own.reason_label : null)
    ?? (textReason ? ownServerCodeText(textReason, own?.host) : null);
  const otherOwn = (["vision", "embedding"] as const).filter(name => savedProviders[name] === "own_server");
  const atHost = own?.host ? ` at ${own.host}` : "";
  if (!settings) { status = "Checking where models run…"; }
  else if (unreadable) { tone = "bad"; status = "Seraph can't read where its models run."; detail = "Nothing was sent anywhere. Reload Settings to try again."; }
  else if (busy) { tone = "warn"; status = busy; }
  else if (savedProvider === "own_server" && stale) {
    // Last-known settings are a statement about the past, never green.
    tone = "warn"; status = `Last known: text is set to your own server${atHost}.`;
  } else if (savedProvider === "own_server" && savedSlot?.status === "ready" && savedSlot.consent_current && !settings.egress_revoked) {
    // A settings statement; whether chat actually runs there is the route's call.
    const ownRoute = isOwnServerRoute(route) ? route : null;
    status = `Text is set to your own server${atHost}.`;
    if (ownRoute && ownRoute.inference_ready) { tone = "good"; detail = own?.cost_label ?? null; }
    else if (ownRoute) {
      // Waiting on the operator's OK is amber, as on the Model card; anything else is blocked.
      tone = ownRoute.reasons.some(code => OWN_SERVER_CONSENT_CODES.has(code)) ? "warn" : "bad";
      detail = <p className="text-[10px] text-retro-text/80" data-testid="own-server-reason">{ownRoute.reason_label
        ?? ownServerCodeText(ownRoute.reasons[0] ?? null, own?.host)}</p>;
    } else { tone = "warn"; detail = "Seraph can't confirm the chat route right now."; }
  } else if (savedProvider === "own_server") {
    tone = "bad"; status = "Text is set to your own server, but it is blocked.";
    detail = <p className="text-[10px] text-retro-text/80" data-testid="own-server-reason">{reasonText ?? ownServerCodeText(null)}</p>;
  } else if (otherOwn.length > 0) {
    const names = listOf(otherOwn.map(name => SLOT_TITLES[name].toLowerCase()));
    const subject = names.charAt(0).toUpperCase() + names.slice(1);
    const verb = otherOwn.length > 1 || otherOwn[0] === "vision" ? "are" : "is";
    if (stale) { tone = "warn"; status = `Last known: text uses NEAR AI. ${subject} ${verb} set to your own server${atHost}.`; }
    else {
      status = `Text uses NEAR AI. ${subject} ${verb} set to your own server${atHost}.`;
      // The worst slot decides; a slot that only waits on the operator (an OK, a Test, a re-index) is amber.
      const tones = otherOwn.map((name): SettingsTone => {
        const slot = own?.slots[name] ?? null;
        if (slot?.status === "ready" && slot.consent_current && !settings?.egress_revoked) {
          return name === "embedding" && own?.embedding_index?.recall_mode !== "semantic" ? "warn" : "good";
        }
        const code = slot?.reason_code ?? (settings?.egress_revoked ? "provider_policy_revoked" : null);
        return code && (OWN_SERVER_CONSENT_CODES.has(code) || OWN_SERVER_EMBEDDING_TEST_CODES.has(code)) ? "warn" : "bad";
      });
      tone = tones.includes("bad") ? "bad" : tones.includes("warn") ? "warn" : "good";
    }
  } else { status = "Text, screenshots and memory search use NEAR AI."; }

  const slotChoice = (name: OwnServerSlotName) => {
    const implemented = OWN_SERVER_IMPLEMENTED_SLOTS.includes(name);
    const value = choices[name];
    const pick = (next: OwnServerProviderChoice) => { if (implemented) setChoices(current => ({ ...current, [name]: next })); };
    return (
      <fieldset key={name} className="flex flex-wrap items-center gap-3 text-[10px]">
        <legend className="sr-only">{`Where ${SLOT_TITLES[name].toLowerCase()} runs`}</legend>
        <span className="w-28 text-retro-text/70" aria-hidden="true">{SLOT_TITLES[name]}</span>
        <label className="flex items-center gap-1">
          <input type="radio" name={`own-server-${name}`} aria-label={`${SLOT_TITLES[name]}: NEAR AI`} checked={value === "near_tee"}
            disabled={disabled || !implemented} onChange={() => pick("near_tee")} />
          NEAR AI
        </label>
        <label className="flex items-center gap-1">
          <input type="radio" name={`own-server-${name}`} aria-label={`${SLOT_TITLES[name]}: Your own server`} checked={value === "own_server"}
            disabled={disabled || !implemented} onChange={() => pick("own_server")} />
          Your own server{implemented ? "" : " (coming soon)"}
        </label>
      </fieldset>
    );
  };

  const keyLine = own?.key_present
    ? `API key saved (fingerprint ${own.credential_fingerprint ?? "unknown"}).`
    : own?.credential_fingerprint ? "A key was saved but can't be read. Enter it again." : "No API key saved.";
  const showKeyInput = replacingKey || !own?.key_present;
  const editing = OWN_SERVER_SLOTS.filter(name => choices[name] === "own_server");

  const server = (
    <>
      <label className="flex flex-col gap-1">Server address
        <input className={inputClass} type="url" aria-label="Server address" placeholder="http://gpu-host:18081/v1"
          maxLength={OWN_SERVER_LIMITS.maxBaseUrlLength} value={url} disabled={disabled}
          onChange={event => { setUrl(event.target.value); setCheckError(null); }} />
      </label>
      <p className="text-retro-text/60">{OWN_SERVER_ADDRESS_NOTE}</p>

      <div className="flex flex-col gap-1">
        <span data-testid="own-server-key-line">{keyLine}</span>
        {showKeyInput ? (
          <label className="flex flex-col gap-1">API key (optional). It is stored locally and never shown again.
            <input className={inputClass} type="password" autoComplete="new-password" aria-label="Server API key"
              maxLength={OWN_SERVER_LIMITS.maxKeyLength} value={keyDraft} disabled={disabled}
              onChange={event => setKeyDraft(event.target.value)} />
          </label>
        ) : (
          <div className="flex flex-wrap gap-3">
            <button type="button" className={settingsLinkClass} disabled={disabled} onClick={() => setReplacingKey(true)}>Replace key</button>
            <button type="button" className={settingsLinkClass} disabled={disabled} onClick={removeKey}>Remove key</button>
          </div>
        )}
        {own?.key_present && replacingKey && (
          <button type="button" className={settingsLinkClass + " w-fit"} onClick={() => { setReplacingKey(false); setKeyDraft(""); }}>Keep the saved key</button>
        )}
        {own?.key_present && !replacingKey && ownSlotsSaved.length > 0 && (
          <p className="text-retro-text/60">Replacing or removing the key needs your OK for {listOf(ownSlotsSaved.map(name => SLOT_USE[name]))} again.</p>
        )}
        {keyDropped && <p className="text-yellow-300" data-testid="own-server-key-dropped">The saved key belongs to the old address and is removed when you save. Enter a key above if the new address needs one.</p>}
      </div>

      <div className="flex flex-col gap-1">
        <button type="button" className={settingsActionClass + " w-fit"} disabled={disabled || (!urlInput && !savedUrl)} onClick={checkServer}>Check server</button>
        <p className="text-retro-text/60">Reads the server's model list. It sends none of your data and runs no model.</p>
        {checkError && <p role="alert" className="text-red-400" data-testid="own-server-check-error">{checkError}</p>}
        {checkCurrent && (
          <div data-testid="own-server-check-result" className="flex flex-col gap-0.5">
            <p>Your server answered in {checkCurrent.latency_ms} ms and lists {checkCurrent.models.length} model{checkCurrent.models.length === 1 ? "" : "s"}.</p>
            {checkCurrent.models_dropped > 0 && <p className="text-retro-text/60">{checkCurrent.models_dropped} more {checkCurrent.models_dropped === 1 ? "entry was" : "entries were"} left out because the name was too long or unusual.</p>}
            {!checkCurrent.saved && <p className="text-retro-text/60">This address is not saved yet. Save uses it.</p>}
            {checkCurrent.saved && checkCurrent.revision_changed && storedSlots.length > 0 && <p className="text-yellow-300">The server's address changed since the last check, so {listOf(storedSlots.map(name => SLOT_USE[name]))} {storedSlots.length > 1 || storedSlots[0] === "vision" ? "need" : "needs"} your OK again.</p>}
          </div>
        )}
        {!checkCurrent && savedEndpoint && (
          <p data-testid="own-server-saved-check" className="text-retro-text/70">Last checked {savedEndpoint.checked_at}: {savedEndpoint.models.length} model{savedEndpoint.models.length === 1 ? "" : "s"} listed.</p>
        )}
        {addressMoved && <p role="alert" className="text-yellow-300" data-testid="own-server-address-moved">{ownServerCodeText("own_server_address_changed", host)}</p>}
        <p className="text-retro-text/60">Models that aren't loaded yet are listed too. The first request to one can be slow while it loads.</p>
      </div>
    </>
  );

  return (
    <div id={OWN_SERVER_PANEL_ID}>
      <SettingsRow label="Where models run" status={status} detail={detail} tone={tone}>
        {settings && !unreadable && (
          <div className="flex flex-col gap-2">
            {slotChoice("text")}
            {slotChoice("vision")}
            <details className="text-[10px]" data-testid="own-server-memory-optional"
              open={memoryOptionalOpen} onToggle={event => setMemoryOptionalOpen(event.currentTarget.open)}>
              <summary className="cursor-pointer text-retro-text/60">Optional: Semantic memory search (requires an embedding model)</summary>
              <div className="mt-1">{slotChoice("embedding")}</div>
            </details>
            {OWN_SERVER_SLOTS.filter(name => choices[name] === "near_tee" && savedProviders[name] === "own_server").map(name => (
              <div key={name} className="flex flex-col gap-1 text-[10px]" data-testid={slotId(name, "back-to-near")}>
                <p>{SLOT_BACK_TO_NEAR[name]}</p>
                <button type="button" className={settingsActionClass + " w-fit"} disabled={disabled} onClick={() => switchToNear(name)}>Use NEAR AI for {SLOT_USE[name]}</button>
              </div>
            ))}
            {editing.length > 0 && (
              <div className="flex flex-col gap-3 border-t border-retro-text/10 pt-2 text-[10px]" data-testid="own-server-editor">
                {choices.text === "own_server" && savedProvider !== "own_server" && (
                  <p className="text-yellow-300" data-testid="own-server-unsaved-hint">
                    Not saved yet — enter your server address, click Check server, pick a model, and click Save below to turn on chat.
                  </p>
                )}
                {server}
                {editing.map(name => (
                  <OwnServerSlotEditor key={name} name={name} settings={settings} own={own} label={labelFor(name)} models={models}
                    host={host} target={target} url={url} urlInput={urlInput} savedUrl={savedUrl} addressChanges={addressChanges}
                    addressMoved={addressMoved} keyDraft={keyDraft}
                    checkRevision={checkCurrent?.endpoint_revision ?? null}
                    checkRevisionChanged={Boolean(checkCurrent?.revision_changed && !addressChanges)}
                    disabled={disabled} busy={busy} stale={stale} runs={runs} resets={resets}
                    run={runAction} onSaveSlot={saveSlot} />
                ))}
              </div>
            )}
          </div>
        )}
        {stale && settings && !unreadable && <p className="text-[10px] text-retro-text/60" data-testid="own-server-stale">Showing last-known settings; changes wait until they load again.</p>}
        {failure && <p role="alert" className="text-[10px] text-red-400" data-testid="own-server-failure">{failure}</p>}
      </SettingsRow>
    </div>
  );
}

// ---- One slot on the own server

interface SlotEditorProps {
  name: OwnServerSlotName;
  settings: ModelFabricSettingsStatus | null;
  own: OwnServerSetupStatus | null;
  /** This slot's honest label at the address a save would store, or null. */
  label: string | null;
  models: string[];
  host: string | null;
  target: string | null;
  url: string;
  urlInput: string;
  savedUrl: string | null;
  addressChanges: boolean;
  addressMoved: boolean;
  keyDraft: string;
  checkRevision: number | null;
  checkRevisionChanged: boolean;
  disabled: boolean;
  busy: string | null;
  stale: boolean;
  runs: number;
  resets: number;
  run: (text: string, body: () => Promise<void>) => void;
  onSaveSlot: (name: OwnServerSlotName, fields: OwnServerSlotFields, acknowledged: boolean) => void;
}

function OwnServerSlotEditor({
  name, settings, own, label, models, host, target, url, urlInput, savedUrl, addressChanges, addressMoved, keyDraft,
  checkRevision, checkRevisionChanged, disabled, busy, stale, runs, resets, run, onSaveSlot,
}: SlotEditorProps) {
  const embedding = name === "embedding";
  const vision = name === "vision";
  const defaults = SLOT_DEFAULTS[name];
  const savedProvider: OwnServerProviderChoice = own?.slot_providers[name] ?? "near_tee";
  const savedSlot = own?.slots[name] ?? null;
  const revision = settings?.egress_revision;
  const revoked = Boolean(settings?.egress_revoked);

  const [model, setModel] = useState(savedSlot?.model_id ?? "");
  const [maxInput, setMaxInput] = useState(String(savedSlot?.max_input_tokens ?? defaults.maxInput));
  const [maxOutput, setMaxOutput] = useState(String(savedSlot?.max_output_tokens ?? defaults.maxOutput));
  const [timeout, setTimeoutText] = useState(String(savedSlot?.timeout_seconds ?? defaults.timeout));
  const [temperature, setTemperature] = useState(savedSlot?.temperature != null ? String(savedSlot.temperature) : "");
  const [batch, setBatch] = useState(String(savedSlot?.max_batch_size ?? OWN_SERVER_LIMITS.defaultBatchSize));
  /** The tick, stored with the exact inputs it was given for; any change un-ticks it in the same render. */
  const [ackFor, setAckFor] = useState<string | null>(null);
  const [test, setTest] = useState<OwnServerTestResult | null>(null);
  const [structured, setStructured] = useState<OwnServerTestResult | null>(null);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  useEffect(() => {
    setModel(savedSlot?.model_id ?? "");
    setMaxInput(String(savedSlot?.max_input_tokens ?? defaults.maxInput));
    setMaxOutput(String(savedSlot?.max_output_tokens ?? defaults.maxOutput));
    setTimeoutText(String(savedSlot?.timeout_seconds ?? defaults.timeout));
    setTemperature(savedSlot?.temperature != null ? String(savedSlot.temperature) : "");
    setBatch(String(savedSlot?.max_batch_size ?? OWN_SERVER_LIMITS.defaultBatchSize));
  }, [savedSlot?.model_id, savedSlot?.max_input_tokens, savedSlot?.max_output_tokens, savedSlot?.timeout_seconds, savedSlot?.temperature,
    savedSlot?.max_batch_size, defaults.maxInput, defaults.maxOutput, defaults.timeout]);
  // A check or a save makes the last Test result a statement about something else.
  useEffect(() => { setTest(null); setStructured(null); }, [resets]);

  const fields = {
    maxInput: intField(maxInput, OWN_SERVER_LIMITS.maxInputTokens),
    // Embeddings produce no text: the backend requires one output token.
    maxOutput: embedding ? 1 : intField(maxOutput, OWN_SERVER_LIMITS.maxOutputTokens),
    timeout: timeoutField(timeout),
    // Embeddings take no temperature.
    temperature: embedding ? null : temperatureField(temperature),
    batch: embedding ? intField(batch, OWN_SERVER_LIMITS.maxBatchSize) : null,
  };
  const fieldsValid = fields.maxInput !== null && fields.maxOutput !== null && fields.timeout !== null && fields.temperature !== undefined
    && (!embedding || fields.batch !== null);
  useEffect(() => { if (!fieldsValid) setAdvancedOpen(true); }, [fieldsValid]);
  /**
   * Whether this save needs a new OK. The backend keeps consent only for an
   * identical slot (carry_own_server_consents), so any slot setting counts:
   * model, limits, timeout, temperature and batch size, as well as the address and key.
   */
  const needsConsent = savedProvider !== "own_server" || !savedSlot || !savedSlot.consent_current || !savedSlot.enabled
    || model !== savedSlot.model_id || fields.maxInput !== savedSlot.max_input_tokens
    || (!embedding && fields.maxOutput !== savedSlot.max_output_tokens) || fields.timeout !== savedSlot.timeout_seconds
    || (!embedding && (fields.temperature ?? null) !== savedSlot.temperature)
    || (embedding && fields.batch !== (savedSlot.max_batch_size ?? OWN_SERVER_LIMITS.defaultBatchSize))
    || addressChanges || Boolean(keyDraft.trim()) || revoked || checkRevisionChanged;
  const ackKey = JSON.stringify([revision, savedSlot?.consent_current ?? null, savedProvider, url, keyDraft, model, maxInput,
    maxOutput, timeout, temperature, batch, checkRevision, label, runs]);
  const acknowledged = ackFor === ackKey;
  const setAcknowledged = (value: boolean) => setAckFor(value ? ackKey : null);
  const modelListed = model !== "" && models.includes(model);
  const canSave = !disabled && target !== null && !addressMoved && modelListed && fieldsValid && label !== null
    && (!needsConsent || acknowledged);
  /** Why Save is off, in plain words (first that applies). */
  const saveBlocker = busy !== null ? null
    : stale ? "Showing last-known settings; changes wait until they load again."
    : !urlInput && !savedUrl ? "Enter the server address."
    : target === null ? "Check this address before you save it."
    : addressMoved ? "Check the server again: its address changed."
    : !model ? "Choose a model."
    : !modelListed ? "Choose a model the server lists."
    : !fieldsValid ? "Fix the limits above."
    : label === null ? `Check the server first, so Seraph can say where your ${SLOT_DATA[name]} goes.`
    : needsConsent && !acknowledged ? "Tick the box above to allow it."
    : null;

  function save() {
    if (!canSave || fields.maxInput === null || fields.maxOutput === null || fields.timeout === null || fields.temperature === undefined
      || (embedding && fields.batch === null)) return;
    onSaveSlot(name, {
      model_id: model, enabled: true, max_input_tokens: fields.maxInput, max_output_tokens: fields.maxOutput,
      timeout_seconds: fields.timeout, temperature: fields.temperature,
      ...(embedding && fields.batch !== null ? { max_batch_size: fields.batch } : {}),
      // Only the operator's own tick in this render; never granted for them.
    }, needsConsent ? acknowledged : false);
  }

  function runTest(capability: OwnServerTestCapability) {
    if (!savedSlot) return;
    const seconds = savedSlot.timeout_seconds;
    const structuredCheck = capability === "structured_output";
    if (structuredCheck) setStructured(null); else setTest(null);
    run(structuredCheck ? "Checking structured output…" : "Testing your server…", async () => {
      const result = await postOwnServerTest(seconds, name, capability);
      if (mounted.current) (structuredCheck ? setStructured : setTest)(result);
    });
  }

  // Test is offered for a ready slot, and for an embedding slot whose only reason is that it needs a (new) Test.
  const testable = savedProvider === "own_server" && savedSlot !== null && (savedSlot.status === "ready"
    || (embedding && savedSlot.consent_current && !revoked && OWN_SERVER_EMBEDDING_TEST_CODES.has(savedSlot.reason_code ?? "")));
  const slotReason = savedSlot?.reason_code
    ? savedSlot.reason_label ?? ownServerCodeText(savedSlot.reason_code, own?.host)
    : own?.reason_code ? own.reason_label ?? ownServerCodeText(own.reason_code, own?.host)
    : revoked ? ownServerCodeText("provider_policy_revoked", own?.host) : null;
  const slotReady = savedSlot?.status === "ready" && savedSlot.consent_current && !revoked;
  const atHost = own?.host ? ` at ${own.host}` : "";

  const testText = (result: OwnServerTestResult): string => {
    if (result.outcome !== "passed") return result.message ?? ownServerCodeText(result.error_code, own?.host);
    const reported = result.response_model ? ` It reported the model ${result.response_model}.` : "";
    if (embedding) {
      const answered = result.latency_ms !== null ? `Your server answered in ${result.latency_ms} ms.` : "Your server answered.";
      return `${answered} ${result.dimension != null ? `Its vectors have ${result.dimension} numbers.` : "It did not say how many numbers its vectors have."}${reported}`;
    }
    return `${result.message ?? (result.latency_ms !== null ? `Your server answered in ${result.latency_ms} ms.` : "Your server answered.")}${reported}`;
  };
  /** Outcome first: `structured_mode` is the mode screenshots use now, not this check's result. */
  const structuredText = (result: OwnServerTestResult): string => {
    if (result.outcome === "passed") return "Your server followed the JSON schema. Screenshot analysis now asks it for answers in that schema.";
    if (result.error_code === "own_server_structured_output_invalid") return "Your server did not follow the JSON schema. Screenshot analysis keeps asking for JSON in the prompt and checks every answer strictly.";
    const current = result.structured_mode === "json_schema" ? "Screenshots keep using the JSON schema."
      : "Screenshots keep asking for JSON in the prompt and checking every answer strictly.";
    return `${ownServerCodeText(result.error_code, own?.host)} ${current}`;
  };

  return (
    <div className="flex flex-col gap-2 border-t border-retro-text/10 pt-2" data-testid={slotId(name, "slot")} role="group"
      aria-label={`${SLOT_TITLES[name]} on your own server`}>
      <p className="font-bold">{SLOT_TITLES[name]} on your own server</p>
      {name !== "text" && savedProvider === "own_server" && (
        <p data-testid={slotId(name, "status")} className={slotReady && !stale ? "text-retro-text/80" : "text-yellow-300"}>
          {stale ? `Last known: ${SLOT_TITLES[name].toLowerCase()} set to your own server${atHost}.`
            : slotReady ? `${SLOT_TITLES[name]}: set to your own server${atHost}. ${own?.cost_label ?? "No charge — this is your own server."}`
            : `${SLOT_TITLES[name]}: blocked. ${slotReason ?? ownServerCodeText(null, own?.host)}`}
        </p>
      )}

      <label className="flex flex-col gap-1">{SLOT_MODEL_TITLE[name]}
        <select aria-label={SLOT_MODEL_LABEL[name]} className={inputClass} value={model} disabled={disabled || models.length === 0 && !model}
          onChange={event => setModel(event.target.value)}>
          <option value="">{models.length ? "Choose a model" : "Check the server to list its models"}</option>
          {models.map(id => <option key={id} value={id}>{id}</option>)}
          {model && !models.includes(model) && <option value={model}>{model} (not listed now)</option>}
        </select>
      </label>
      {model && !modelListed && models.length > 0 && <p className="text-yellow-300">{ownServerCodeText("own_server_model_not_listed", host)}</p>}

      <details className="text-[10px]" data-testid={slotId(name, "advanced")} open={advancedOpen}
        onToggle={event => setAdvancedOpen(event.currentTarget.open)}>
        <summary className="cursor-pointer text-retro-text/60">Advanced limits & timeout</summary>
        <div className="mt-2 flex flex-col gap-2">
          <div className="grid grid-cols-[minmax(0,12rem)_minmax(0,8rem)] items-center gap-x-2 gap-y-1">
            <label htmlFor={slotId(name, "max-input")}>{fieldLabel(name, "max input tokens")}</label>
            <input id={slotId(name, "max-input")} className={inputClass} inputMode="numeric" value={maxInput} disabled={disabled}
              onChange={event => setMaxInput(event.target.value)} aria-invalid={fields.maxInput === null} />
            {!embedding && (<>
              <label htmlFor={slotId(name, "max-output")}>{fieldLabel(name, "max output tokens")}</label>
              <input id={slotId(name, "max-output")} className={inputClass} inputMode="numeric" value={maxOutput} disabled={disabled}
                onChange={event => setMaxOutput(event.target.value)} aria-invalid={fields.maxOutput === null} />
            </>)}
            {embedding && (<>
              <label htmlFor={slotId(name, "batch")}>{fieldLabel(name, "inputs per request (1–64)")}</label>
              <input id={slotId(name, "batch")} className={inputClass} inputMode="numeric" value={batch} disabled={disabled}
                onChange={event => setBatch(event.target.value)} aria-invalid={fields.batch === null} />
            </>)}
            <label htmlFor={slotId(name, "timeout")}>{fieldLabel(name, "timeout (seconds)")}</label>
            <input id={slotId(name, "timeout")} className={inputClass} inputMode="decimal" value={timeout} disabled={disabled}
              onChange={event => setTimeoutText(event.target.value)} aria-invalid={fields.timeout === null} />
            {!embedding && (<>
              <label htmlFor={slotId(name, "temperature")}>{fieldLabel(name, "temperature (optional, 0–2)")}</label>
              <input id={slotId(name, "temperature")} className={inputClass} inputMode="decimal" value={temperature} disabled={disabled}
                onChange={event => setTemperature(event.target.value)} aria-invalid={fields.temperature === undefined} />
            </>)}
          </div>
          <p className="text-retro-text/60" data-testid={slotId(name, "timeout-note")}>{OWN_SERVER_TIMEOUT_NOTE}</p>
          {!fieldsValid && <p className="text-yellow-300">{embedding
            ? `Input tokens 1–${OWN_SERVER_LIMITS.maxInputTokens.toLocaleString("en-US")}, inputs per request 1–${OWN_SERVER_LIMITS.maxBatchSize}, timeout 1–600 seconds.`
            : `Input tokens 1–${OWN_SERVER_LIMITS.maxInputTokens.toLocaleString("en-US")}, output tokens 1–${OWN_SERVER_LIMITS.maxOutputTokens.toLocaleString("en-US")}, timeout 1–600 seconds, temperature empty or 0–2.`}</p>}
        </div>
      </details>

      {needsConsent && (label ? (
        <label className="flex items-start gap-2" data-testid={slotId(name, "consent")}>
          <input type="checkbox" aria-label={`${label}. I allow this for ${SLOT_USE[name]}.`} checked={acknowledged} disabled={disabled}
            onChange={event => setAcknowledged(event.target.checked)} />
          <span><strong>{label}.</strong> Seraph can't see what the server does with it. I allow this for {SLOT_PURPOSE[name]}.</span>
        </label>
      ) : (
        <p className="text-retro-text/60" data-testid={slotId(name, "no-label")}>Check the server first. Seraph asks for your OK only once it can say where your {SLOT_DATA[name]} goes.</p>
      ))}

      <div className="flex flex-wrap items-center gap-3">
        <button type="button" className={settingsActionClass} disabled={!canSave} onClick={save}>
          {savedProvider === "own_server" ? (name === "text" ? "Save" : `Save ${SLOT_USE[name]}`) : `Save and use for ${SLOT_USE[name]}`}
        </button>
        <span className="text-retro-text/60">No charge in Seraph: this is your own server. There is no fallback to NEAR if it is down.</span>
      </div>
      {saveBlocker && <p className="text-retro-text/70" data-testid={slotId(name, "save-blocker")}>{saveBlocker}</p>}

      {embedding && savedProvider === "own_server" && savedSlot && (
        <p data-testid="own-server-embedding-saved-test" className="text-retro-text/70">{savedSlot.test
          ? `Last passing Test ${savedSlot.test.checked_at}: vectors of ${savedSlot.test.dimension ?? "?"} numbers.`
          : "Memory search needs one passing Test before it can use this model, so Seraph knows the size of its vectors."}</p>
      )}
      {vision && savedProvider === "own_server" && savedSlot && (
        <p data-testid="own-server-vision-structured" className="text-retro-text/70">{savedSlot.structured_output?.mode === "json_schema"
          ? `Screenshot answers: in a JSON schema your server followed${savedSlot.structured_output.checked_at ? ` (checked ${savedSlot.structured_output.checked_at})` : ""}.`
          : "Screenshot answers: Seraph asks for JSON in the prompt and checks every answer strictly. Check structured output to see whether your server can follow a JSON schema instead."}</p>
      )}

      {testable && savedSlot && (
        <div className="flex flex-col gap-1" data-testid={slotId(name, "test")}>
          <div className="flex flex-wrap items-center gap-3">
            <button type="button" className={settingsActionClass + " w-fit"} disabled={disabled}
              onClick={() => runTest(name === "text" ? "text" : name)}>{name === "text" ? "Test" : `Test ${SLOT_USE[name]}`}</button>
            {vision && (
              <button type="button" className={settingsActionClass + " w-fit"} disabled={disabled}
                onClick={() => runTest("structured_output")}>Check structured output</button>
            )}
          </div>
          <p className="text-retro-text/60">{SLOT_TEST_SENDS[name]} to {savedSlot.model_id}. The first call to a model that isn't loaded yet can be slow; Test waits up to {Math.min(Math.ceil(savedSlot.timeout_seconds), OWN_SERVER_TEST_MAX_SECONDS)} seconds.</p>
          {vision && <p className="text-retro-text/60">Check structured output sends one fixed request that asks for an answer in a JSON schema. If your server follows it, screenshot analysis asks for that schema; if not, it keeps asking for JSON in the prompt and checks every answer strictly.</p>}
          {test && (
            <p role="status" data-testid={slotId(name, "test-result")} className={test.outcome === "passed" ? "text-green-400" : "text-red-400"}>
              {testText(test)}
            </p>
          )}
          {structured && (
            <p role="status" data-testid="own-server-vision-structured-result"
              className={structured.outcome === "passed" ? "text-green-400" : "text-yellow-300"}>{structuredText(structured)}</p>
          )}
        </div>
      )}

      {embedding && savedProvider === "own_server" && (
        <OwnServerEmbeddingIndex index={own?.embedding_index ?? null} slot={savedSlot} revision={revision}
          disabled={disabled} runs={runs} host={own?.host ?? host} run={run} />
      )}
    </div>
  );
}

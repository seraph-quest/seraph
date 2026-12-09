import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import {
  OWN_SERVER_IMPLEMENTED_SLOTS, OWN_SERVER_LIMITS, OWN_SERVER_TEST_MAX_SECONDS, OWN_SERVER_WORDED_CODES, ownServerCodeText, ownServerErrorCode,
  ownServerSavePayload,
} from "../../lib/modelFabric";
import type {
  ModelFabricSettingsStatus, OwnServerCheckResult, OwnServerProviderChoice, OwnServerSlotName, OwnServerTestResult,
} from "../../lib/modelFabric";
import { CLIENT_STOPPED_WAITING, OwnServerRequestError, postOwnServerCheck, postOwnServerTest } from "../../lib/ownServerActions";
import { OWN_SERVER_CONSENT_CODES, isOwnServerRoute } from "./ModelCard";
import type { ChatRouteReadiness } from "./ModelCard";
import { SettingsRow, settingsActionClass, settingsLinkClass } from "./settingsLayout";
import type { SettingsTone } from "./settingsLayout";

/**
 * Settings → Model, "Where models run" (ADR-040, #1452 PR 3). Per slot, NEAR
 * AI or Your own server. Only text can move today; screenshots and memory
 * search show NEAR AI with the own-server choice marked "coming soon". Nothing
 * is saved until the operator clicks Save, the consent tick is never
 * pre-ticked, and the server is contacted only by "Check server" and "Test".
 */

export const OWN_SERVER_PANEL_ID = "settings-own-server";

/** Bring the panel into view (the Model card's "server settings" buttons). */
export function scrollToOwnServerPanel(): void {
  document.getElementById(OWN_SERVER_PANEL_ID)?.scrollIntoView?.({ block: "start" });
}

const TEXT_DEFAULTS = { maxInput: 32768, maxOutput: 2048, timeout: OWN_SERVER_LIMITS.defaultTimeoutSeconds };
const SLOT_TITLES: Record<OwnServerSlotName, string> = { text: "Text", vision: "Screenshots", embedding: "Memory search" };
const inputClass = "min-w-0 border border-retro-text/20 bg-retro-bg px-1 py-0.5 text-[10px] text-retro-text disabled:opacity-40";
export const OWN_SERVER_TIMEOUT_NOTE = "Up to 600 seconds. While a slow model loads, it holds Seraph's one shared inference slot, so every other request, NEAR chat included, waits behind it. Use Test to load the model before you rely on it.";
export const OWN_SERVER_ADDRESS_NOTE = "Only a server on this computer, your local network or Tailscale. If this computer moves between networks, use https or a Tailscale name: a private address can belong to another machine on another network.";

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
  const savedProvider: OwnServerProviderChoice = own?.slot_providers.text ?? "near_tee";
  const savedSlot = own?.slots.text ?? null;
  const savedUrl = own?.base_url ?? null;
  const unreadable = Boolean(settings?.own_server_metadata_unavailable
    || (settings?.configuration_status != null && settings.configuration_status !== "ready"));

  const [choice, setChoice] = useState<OwnServerProviderChoice>(savedProvider);
  const [url, setUrl] = useState(savedUrl ?? "");
  const [keyDraft, setKeyDraft] = useState("");
  const [replacingKey, setReplacingKey] = useState(false);
  const [check, setCheck] = useState<SessionCheck | null>(null);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [model, setModel] = useState(savedSlot?.model_id ?? "");
  const [maxInput, setMaxInput] = useState(String(savedSlot?.max_input_tokens ?? TEXT_DEFAULTS.maxInput));
  const [maxOutput, setMaxOutput] = useState(String(savedSlot?.max_output_tokens ?? TEXT_DEFAULTS.maxOutput));
  const [timeout, setTimeoutText] = useState(String(savedSlot?.timeout_seconds ?? TEXT_DEFAULTS.timeout));
  const [temperature, setTemperature] = useState(savedSlot?.temperature != null ? String(savedSlot.temperature) : "");
  /** The tick, stored with the exact inputs it was given for; any change un-ticks it in the same render. */
  const [ackFor, setAckFor] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [test, setTest] = useState<OwnServerTestResult | null>(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

  // The form follows what the backend stored whenever that changes.
  useEffect(() => { setChoice(savedProvider); }, [savedProvider]);
  useEffect(() => { setUrl(savedUrl ?? ""); }, [savedUrl]);
  useEffect(() => {
    setModel(savedSlot?.model_id ?? "");
    setMaxInput(String(savedSlot?.max_input_tokens ?? TEXT_DEFAULTS.maxInput));
    setMaxOutput(String(savedSlot?.max_output_tokens ?? TEXT_DEFAULTS.maxOutput));
    setTimeoutText(String(savedSlot?.timeout_seconds ?? TEXT_DEFAULTS.timeout));
    setTemperature(savedSlot?.temperature != null ? String(savedSlot.temperature) : "");
  }, [savedSlot?.model_id, savedSlot?.max_input_tokens, savedSlot?.max_output_tokens, savedSlot?.timeout_seconds, savedSlot?.temperature]);

  const urlInput = url.trim();
  const checkCurrent = check !== null && check.input === urlInput ? check.result : null;
  /** The normalized address a save would store, or null when it still needs a check. */
  const target = checkCurrent ? checkCurrent.base_url : savedUrl !== null && urlInput === savedUrl ? savedUrl : null;
  const savedEndpoint = target !== null && target === savedUrl ? own?.endpoint ?? null : null;
  const models = checkCurrent ? checkCurrent.models : savedEndpoint?.models ?? [];
  const addressMoved = Boolean(!checkCurrent && savedEndpoint?.address_changed);
  const host = (target && hostOf(target)) ?? own?.host ?? hostOf(urlInput);
  const label = checkCurrent ? checkCurrent.label : target === savedUrl ? (savedSlot?.label ?? own?.label ?? null) : null;
  const addressChanges = target !== null && target !== savedUrl;
  const keyDropped = Boolean(addressChanges && savedUrl !== null && own?.credential_fingerprint && !keyDraft.trim()
    && !sameOrigin(savedUrl, target as string));

  const fields = {
    maxInput: intField(maxInput, OWN_SERVER_LIMITS.maxInputTokens),
    maxOutput: intField(maxOutput, OWN_SERVER_LIMITS.maxOutputTokens),
    timeout: timeoutField(timeout),
    temperature: temperatureField(temperature),
  };
  const fieldsValid = fields.maxInput !== null && fields.maxOutput !== null && fields.timeout !== null && fields.temperature !== undefined;
  /**
   * Whether this save needs a new OK. The backend keeps consent only for an
   * identical slot (carry_own_server_consents), so any slot setting counts:
   * model, limits, timeout and temperature, as well as the address and key.
   */
  const needsConsent = savedProvider !== "own_server" || !savedSlot || !savedSlot.consent_current || !savedSlot.enabled
    || model !== savedSlot.model_id || fields.maxInput !== savedSlot.max_input_tokens
    || fields.maxOutput !== savedSlot.max_output_tokens || fields.timeout !== savedSlot.timeout_seconds
    || (fields.temperature ?? null) !== savedSlot.temperature
    || addressChanges || Boolean(keyDraft.trim()) || Boolean(settings?.egress_revoked)
    || Boolean(checkCurrent?.revision_changed && !addressChanges);
  const ackKey = JSON.stringify([revision, savedSlot?.consent_current ?? null, choice, url, keyDraft, model, maxInput,
    maxOutput, timeout, temperature, checkCurrent?.endpoint_revision ?? null, label]);
  const acknowledged = ackFor === ackKey;
  const setAcknowledged = (value: boolean) => setAckFor(value ? ackKey : null);
  const disabled = busy !== null || stale || unreadable || !Number.isSafeInteger(revision);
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
    : label === null ? "Check the server first, so Seraph can say where your text goes."
    : needsConsent && !acknowledged ? "Tick the box above to allow it."
    : null;

  async function run(text: string, body: () => Promise<void>) {
    setBusy(text); setFailure(null);
    try { await body(); }
    catch (reason) { if (mounted.current) setFailure(ownServerFailureText(reason, host)); }
    finally {
      // Always re-read: the panel renders whatever the backend now says (a local read; the server is not contacted).
      try { await onRefresh(); } catch { /* the Model card shows its own metadata warning */ }
      if (mounted.current) { setBusy(null); setAckFor(null); }
    }
  }

  function checkServer() {
    if (revision === undefined || (!urlInput && !savedUrl)) return;
    const input = urlInput;
    setCheckError(null); setTest(null);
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

  function save() {
    if (!canSave || revision === undefined || target === null || fields.maxInput === null || fields.maxOutput === null
      || fields.timeout === null || fields.temperature === undefined) return;
    const payload = ownServerSavePayload({
      revision, base_url: addressChanges ? target : undefined, providers: { text: "own_server" },
      text: { model_id: model, enabled: true, max_input_tokens: fields.maxInput, max_output_tokens: fields.maxOutput,
        timeout_seconds: fields.timeout, temperature: fields.temperature },
      // Only the operator's own tick in this render; never granted for them.
      acknowledged: needsConsent ? acknowledged : false, api_key: keyDraft,
    });
    void run("Saving…", async () => {
      try {
        await onSave(payload);
        if (mounted.current) { setCheck(null); setReplacingKey(false); setTest(null); }
      } finally {
        // The key never stays in the page, saved or not.
        if (mounted.current) setKeyDraft("");
      }
    });
  }

  function useNear() {
    if (revision === undefined) return;
    void run("Switching text to NEAR AI…", async () => {
      await onSave(ownServerSavePayload({ revision, providers: { text: "near_tee" } }));
      if (mounted.current) setTest(null);
    });
  }

  function removeKey() {
    if (revision === undefined) return;
    void run("Removing the key…", async () => {
      await onSave(ownServerSavePayload({ revision, clear_api_key: true }));
      if (mounted.current) { setKeyDraft(""); setReplacingKey(false); }
    });
  }

  function runTest() {
    if (!savedSlot) return;
    const seconds = savedSlot.timeout_seconds;
    setTest(null);
    void run("Testing your server…", async () => {
      const result = await postOwnServerTest(seconds);
      if (mounted.current) setTest(result);
    });
  }

  // ---- what the panel says
  let tone: SettingsTone = "off";
  let status: string;
  let detail: ReactNode = null;
  const textReason = savedSlot?.reason_code ?? own?.reason_code ?? (settings?.egress_revoked ? "provider_policy_revoked" : null);
  const reasonText = (savedSlot?.reason_code ? savedSlot.reason_label : null) ?? (own?.reason_code ? own.reason_label : null)
    ?? (textReason ? ownServerCodeText(textReason, own?.host) : null);
  if (!settings) { status = "Checking where models run…"; }
  else if (unreadable) { tone = "bad"; status = "Seraph can't read where its models run."; detail = "Nothing was sent anywhere. Reload Settings to try again."; }
  else if (busy) { tone = "warn"; status = busy; }
  else if (savedProvider === "own_server" && stale) {
    // Last-known settings are a statement about the past, never green.
    tone = "warn"; status = `Last known: text is set to your own server${own?.host ? ` at ${own.host}` : ""}.`;
  } else if (savedProvider === "own_server" && savedSlot?.status === "ready" && savedSlot.consent_current && !settings.egress_revoked) {
    // A settings statement; whether chat actually runs there is the route's call.
    const ownRoute = isOwnServerRoute(route) ? route : null;
    status = `Text is set to your own server${own?.host ? ` at ${own.host}` : ""}.`;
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
  } else { status = "Text, screenshots and memory search use NEAR AI."; }

  const slotChoice = (name: OwnServerSlotName) => {
    const implemented = OWN_SERVER_IMPLEMENTED_SLOTS.includes(name);
    const value = name === "text" ? choice : own?.slot_providers[name] ?? "near_tee";
    return (
      <fieldset key={name} className="flex flex-wrap items-center gap-3 text-[10px]">
        <legend className="sr-only">{`Where ${SLOT_TITLES[name].toLowerCase()} runs`}</legend>
        <span className="w-28 text-retro-text/70" aria-hidden="true">{SLOT_TITLES[name]}</span>
        <label className="flex items-center gap-1">
          <input type="radio" name={`own-server-${name}`} aria-label={`${SLOT_TITLES[name]}: NEAR AI`} checked={value === "near_tee"}
            disabled={disabled || !implemented} onChange={() => { if (name === "text") setChoice("near_tee"); }} />
          NEAR AI
        </label>
        <label className="flex items-center gap-1">
          <input type="radio" name={`own-server-${name}`} aria-label={`${SLOT_TITLES[name]}: Your own server`} checked={value === "own_server"}
            disabled={disabled || !implemented} onChange={() => { if (name === "text") setChoice("own_server"); }} />
          Your own server{implemented ? "" : " (coming soon)"}
        </label>
      </fieldset>
    );
  };

  const keyLine = own?.key_present
    ? `API key saved (fingerprint ${own.credential_fingerprint ?? "unknown"}).`
    : own?.credential_fingerprint ? "A key was saved but can't be read. Enter it again." : "No API key saved.";
  const showKeyInput = replacingKey || !own?.key_present;

  const editor = (
    <div className="flex flex-col gap-3 border-t border-retro-text/10 pt-2 text-[10px]" data-testid="own-server-editor">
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
        {own?.key_present && !replacingKey && savedProvider === "own_server" && (
          <p className="text-retro-text/60">Replacing or removing the key needs your OK for text again.</p>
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
            {checkCurrent.saved && checkCurrent.revision_changed && savedSlot && <p className="text-yellow-300">The server's address changed since the last check, so text needs your OK again.</p>}
          </div>
        )}
        {!checkCurrent && savedEndpoint && (
          <p data-testid="own-server-saved-check" className="text-retro-text/70">Last checked {savedEndpoint.checked_at}: {savedEndpoint.models.length} model{savedEndpoint.models.length === 1 ? "" : "s"} listed.</p>
        )}
        {addressMoved && <p role="alert" className="text-yellow-300" data-testid="own-server-address-moved">{ownServerCodeText("own_server_address_changed", host)}</p>}
        <p className="text-retro-text/60">Models that aren't loaded yet are listed too. The first request to one can be slow while it loads.</p>
      </div>

      <label className="flex flex-col gap-1">Text model
        <select aria-label="Text model on your server" className={inputClass} value={model} disabled={disabled || models.length === 0 && !model}
          onChange={event => setModel(event.target.value)}>
          <option value="">{models.length ? "Choose a model" : "Check the server to list its models"}</option>
          {models.map(id => <option key={id} value={id}>{id}</option>)}
          {model && !models.includes(model) && <option value={model}>{model} (not listed now)</option>}
        </select>
      </label>
      {model && !modelListed && models.length > 0 && <p className="text-yellow-300">{ownServerCodeText("own_server_model_not_listed", host)}</p>}

      <div className="grid grid-cols-[minmax(0,12rem)_minmax(0,8rem)] items-center gap-x-2 gap-y-1">
        <label htmlFor="own-server-max-input">Max input tokens</label>
        <input id="own-server-max-input" className={inputClass} inputMode="numeric" value={maxInput} disabled={disabled}
          onChange={event => setMaxInput(event.target.value)} aria-invalid={fields.maxInput === null} />
        <label htmlFor="own-server-max-output">Max output tokens</label>
        <input id="own-server-max-output" className={inputClass} inputMode="numeric" value={maxOutput} disabled={disabled}
          onChange={event => setMaxOutput(event.target.value)} aria-invalid={fields.maxOutput === null} />
        <label htmlFor="own-server-timeout">Timeout (seconds)</label>
        <input id="own-server-timeout" className={inputClass} inputMode="decimal" value={timeout} disabled={disabled}
          onChange={event => setTimeoutText(event.target.value)} aria-invalid={fields.timeout === null} />
        <label htmlFor="own-server-temperature">Temperature (optional, 0–2)</label>
        <input id="own-server-temperature" className={inputClass} inputMode="decimal" value={temperature} disabled={disabled}
          onChange={event => setTemperature(event.target.value)} aria-invalid={fields.temperature === undefined} />
      </div>
      <p className="text-retro-text/60" data-testid="own-server-timeout-note">{OWN_SERVER_TIMEOUT_NOTE}</p>
      {!fieldsValid && <p className="text-yellow-300">Input tokens 1–{OWN_SERVER_LIMITS.maxInputTokens.toLocaleString("en-US")}, output tokens 1–{OWN_SERVER_LIMITS.maxOutputTokens.toLocaleString("en-US")}, timeout 1–600 seconds, temperature empty or 0–2.</p>}

      {needsConsent && (label ? (
        <label className="flex items-start gap-2" data-testid="own-server-consent">
          <input type="checkbox" aria-label={`${label}. I allow this for text.`} checked={acknowledged} disabled={disabled}
            onChange={event => setAcknowledged(event.target.checked)} />
          <span><strong>{label}.</strong> Seraph can't see what the server does with it. I allow this for chat, reports and other text requests.</span>
        </label>
      ) : (
        <p className="text-retro-text/60" data-testid="own-server-no-label">Check the server first. Seraph asks for your OK only once it can say where your text goes.</p>
      ))}

      <div className="flex flex-wrap items-center gap-3">
        <button type="button" className={settingsActionClass} disabled={!canSave} onClick={save}>
          {savedProvider === "own_server" ? "Save" : "Save and use for text"}
        </button>
        <span className="text-retro-text/60">No charge in Seraph: this is your own server. There is no fallback to NEAR if it is down.</span>
      </div>
      {saveBlocker && <p className="text-retro-text/70" data-testid="own-server-save-blocker">{saveBlocker}</p>}

      {savedProvider === "own_server" && savedSlot?.status === "ready" && (
        <div className="flex flex-col gap-1" data-testid="own-server-test">
          <button type="button" className={settingsActionClass + " w-fit"} disabled={disabled} onClick={runTest}>Test</button>
          <p className="text-retro-text/60">Sends one real request with fixed text (none of your data) to {savedSlot.model_id}. The first call to a model that isn't loaded yet can be slow; Test waits up to {Math.min(Math.ceil(savedSlot.timeout_seconds), OWN_SERVER_TEST_MAX_SECONDS)} seconds.</p>
          {test && (
            <p role="status" data-testid="own-server-test-result" className={test.outcome === "passed" ? "text-green-400" : "text-red-400"}>
              {test.outcome === "passed"
                ? `${test.message ?? (test.latency_ms !== null ? `Your server answered in ${test.latency_ms} ms.` : "Your server answered.")}${test.response_model ? ` It reported the model ${test.response_model}.` : ""}`
                : test.message ?? ownServerCodeText(test.error_code, own?.host)}
            </p>
          )}
        </div>
      )}
    </div>
  );

  return (
    <div id={OWN_SERVER_PANEL_ID}>
      <SettingsRow label="Where models run" status={status} detail={detail} tone={tone}>
        {settings && !unreadable && (
          <div className="flex flex-col gap-2">
            {(["text", "vision", "embedding"] as const).map(slotChoice)}
            {choice === "near_tee" && savedProvider === "own_server" && (
              <div className="flex flex-col gap-1 text-[10px]">
                <p>Text goes back to NEAR AI. Your NEAR chat setup is kept, but it needs your OK again in the Model card.</p>
                <button type="button" className={settingsActionClass + " w-fit"} disabled={disabled} onClick={useNear}>Use NEAR AI for text</button>
              </div>
            )}
            {choice === "own_server" && editor}
          </div>
        )}
        {stale && settings && !unreadable && <p className="text-[10px] text-retro-text/60" data-testid="own-server-stale">Showing last-known settings; changes wait until they load again.</p>}
        {failure && <p role="alert" className="text-[10px] text-red-400" data-testid="own-server-failure">{failure}</p>}
      </SettingsRow>
    </div>
  );
}

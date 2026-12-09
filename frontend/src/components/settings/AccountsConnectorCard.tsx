import { useState } from "react";
import { SettingsRow, settingsActionClass, settingsLinkClass } from "./settingsLayout";
import {
  connectorsApi, ConnectorRequestError,
  type ConnectorItem, type ConnectorSend, type SendReview,
} from "../../lib/connectorsApi";
import {
  MODEL_CONSENT, cardView, choosableReads, dataClassWords, liveConnections, primarySelector, readConsent, selectorNoun,
  sendConsent, sendLine,
} from "../../lib/connectorCopy";

/**
 * The generic Accounts card for one SDK connector (#1309 slice 5, design §6).
 *
 * Above the fold: the name, one plain status line and at most one button.
 * Sends that wait on the operator are listed in plain words; approving one
 * shows the exact message first and passes back the digest of what was shown,
 * so the approval binds to exactly that. Everything else (account, scopes with
 * their reasons, data classes, the profile row, stopping a read, Disconnect)
 * sits under a closed Details. The backend owns every check.
 */

type Api = typeof connectorsApi;

function newKey(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto ? crypto.randomUUID() : String(Date.now()) + Math.random();
}

function failureText(failure: unknown): string {
  if (failure instanceof ConnectorRequestError) {
    if (failure.code === "connectors_capability_unavailable") return "Connectors are turned off right now. Nothing changed.";
    if (failure.code === "connector_runtime_missing") return "This connector isn't ready in this build yet. Nothing changed.";
    return "That didn't work, and nothing changed. Try again.";
  }
  return "Seraph couldn't reach its backend. Nothing changed.";
}

export function AccountsConnectorCard({ item, onChanged, api = connectorsApi, navigate }: {
  item: ConnectorItem;
  onChanged: () => void;
  api?: Api;
  /** Leaves for the provider's sign-in page; tests pass a spy. */
  navigate?: (url: string) => void;
}) {
  const view = cardView(item);
  const connection = view.connection;
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [choosing, setChoosing] = useState(false);
  const [picked, setPicked] = useState("");
  const [days, setDays] = useState("7");
  const [readTick, setReadTick] = useState(false);
  const [modelTick, setModelTick] = useState(false);
  const [reviews, setReviews] = useState<Record<string, SendReview>>({});
  const selector = primarySelector(item);
  const reads = choosableReads(item);
  const wantsDays = reads.some((cap) => cap.grant_selectors.includes("how_far_back"));
  const leave = navigate ?? ((url: string) => window.location.assign(url));

  async function run(work: () => Promise<unknown>, done?: string) {
    if (busy) return;
    setBusy(true);
    setMessage(null);
    try {
      await work();
      if (done) setMessage(done);
      onChanged();
    } catch (failure) {
      setMessage(failureText(failure));
    } finally {
      setBusy(false);
    }
  }

  function connect(replacesConnectionId?: string) {
    const method = item.auth_methods.find((value) => value.kind === "oauth2_pkce") ?? item.auth_methods[0];
    if (!method) return;
    void run(async () => {
      // Only Reconnect names the connection it replaces; a plain Connect replaces nothing.
      const start = await api.connect(item.connector_id, method.id, replacesConnectionId);
      leave(start.authorize_url);
    });
  }

  function primaryAction() {
    const kind = view.action?.kind;
    if (kind === "connect" || kind === "connect_again") connect();
    else if (kind === "reconnect" && connection) connect(connection.connection_id);
    else if (kind === "cancel_sign_in" && connection) void run(() => api.cancelConnect(connection.connection_id));
    else if (kind === "choose" || kind === "change") setChoosing(true);
  }

  function activeGrants() {
    return (connection?.grants ?? []).filter((grant) => grant.state === "active")
      .map((grant) => ({ grant_id: grant.grant_id, expected_revision: grant.revision }));
  }

  function allow() {
    if (!connection || !selector || !readTick) return;
    const values = [...new Set(picked.split(",").map((value) => value.trim().replace(/^#/, "")).filter(Boolean))];
    const howFar = Number(days);
    if (!values.length || (wantsDays && (!Number.isInteger(howFar) || howFar < 1))) {
      setMessage(`Pick at least one ${selectorNoun(selector, 1)}${wantsDays ? " and a number of days" : ""}.`);
      return;
    }
    void run(async () => {
      // One request, one transaction: the old grants end and the new ones start together, or nothing changes.
      await api.replaceGrants(connection.connection_id, {
        expected_connection_revision: connection.revision,
        grants: reads.map((cap) => ({ capability_id: cap.id, selectors: Object.fromEntries(
          cap.grant_selectors.map((name) => [name, name === "how_far_back" ? howFar : values])) })),
        replace: activeGrants(), model_egress_allowed: modelTick });
      setChoosing(false);
      setReadTick(false);
    }, "Saved.");
  }

  function stopSharing() {
    if (!connection) return;
    // Withdrawing consent is never gated: one plain revoke per grant, whatever the manifest or setup says.
    void run(async () => {
      for (const grant of connection.grants.filter((value) => value.state === "active")) {
        await api.revokeGrant(grant.grant_id, grant.revision);
      }
      setChoosing(false);
    }, "Seraph stopped reading.");
  }

  async function review(send: ConnectorSend) {
    try {
      const shown = await api.getSend(send.job_id);
      setReviews((current) => ({ ...current, [send.job_id]: shown }));
    } catch (failure) {
      setMessage(failureText(failure));
    }
  }

  function approveAndSend(send: ConnectorSend) {
    const shown = reviews[send.job_id]?.review;
    if (!shown) return;
    void run(async () => {
      // The digest of exactly what was shown above: the approval binds to it.
      await api.approveShown(send.approval_id, shown.payload_digest);
      await api.send(send.job_id);
    });
  }

  // Every send that still needs the operator, always; of the ones that ended unsent, only the last five.
  const allSends = connection?.sends ?? [];
  const waiting = allSends.filter((send) => sendLine(item, send).needs !== null);
  const endedUnsent = allSends.filter((send) => sendLine(item, send).needs === null && send.status !== "succeeded").slice(-5);
  const sends = allSends.filter((send) => waiting.includes(send) || endedUnsent.includes(send));
  const runningReads = connection?.reads.filter((read) => ["accepted", "queued", "running"].includes(read.status)) ?? [];
  // Every connection still holding a key, grants or drafts keeps its own Disconnect (an older one too).
  // A connection stuck in "revoking" (a crashed Disconnect) shows it too, so the cut can be finished.
  const disconnectable = liveConnections(item);
  const action = view.action
    ? <button type="button" className={settingsActionClass} disabled={busy} onClick={primaryAction}>{view.action.label}</button>
    : undefined;

  return (
    <SettingsRow label={item.display_name} status={view.status} tone={view.tone} action={action}>
      {choosing && connection && selector && (
        <form aria-label={`Choose ${selectorNoun(selector)}`} className="flex flex-col gap-1 text-[10px]"
          onSubmit={(event) => { event.preventDefault(); allow(); }}>
          <label className="flex flex-col gap-0.5">
            {selectorNoun(selector)[0].toUpperCase() + selectorNoun(selector).slice(1)} (separate with commas)
            <input value={picked} onChange={(event) => setPicked(event.target.value)}
              className="border border-retro-text/20 bg-retro-bg px-1 py-0.5 text-retro-text" />
          </label>
          {wantsDays && (
            <label className="flex flex-col gap-0.5">How many days back
              <input inputMode="numeric" value={days} onChange={(event) => setDays(event.target.value)}
                className="border border-retro-text/20 bg-retro-bg px-1 py-0.5 text-retro-text" />
            </label>
          )}
          <label><input type="checkbox" checked={readTick} onChange={(event) => setReadTick(event.target.checked)} /> {readConsent(item)}</label>
          <label><input type="checkbox" checked={modelTick} onChange={(event) => setModelTick(event.target.checked)} /> {MODEL_CONSENT}</label>
          <div className="flex gap-2">
            <button type="submit" className={settingsActionClass} disabled={busy || !readTick}>Allow</button>
            <button type="button" className={settingsLinkClass} onClick={() => setChoosing(false)}>Not now</button>
            {view.state === "reading" && <button type="button" className={settingsLinkClass} disabled={busy} onClick={stopSharing}>Stop reading</button>}
          </div>
        </form>
      )}
      {sends.length > 0 && (
        <ul aria-label="Messages" className="flex flex-col gap-1 text-[10px]">
          {sends.map((send) => {
            const line = sendLine(item, send);
            const shown = reviews[send.job_id]?.review;
            return (
              <li key={send.job_id} className="flex flex-col gap-1">
                <span>{line.text}</span>
                {line.needs === "review" && !shown && (
                  <button type="button" className={settingsLinkClass} onClick={() => void review(send)}>Read it first</button>
                )}
                {line.needs === "review" && shown && (
                  <div className="flex flex-col gap-1 border border-retro-text/15 px-2 py-1">
                    <p>{sendConsent(item, send, shown.payload)}</p>
                    <dl aria-label="Exact message">
                      {Object.entries(shown.payload).map(([field, value]) => (
                        <div key={field} className="flex gap-2"><dt className="text-retro-text/60">{field.replace(/_/g, " ")}</dt><dd className="whitespace-pre-wrap">{value === null || value === undefined ? "(none)" : String(value)}</dd></div>
                      ))}
                    </dl>
                    <div className="flex gap-2">
                      <button type="button" className={settingsActionClass} disabled={busy} onClick={() => approveAndSend(send)}>Send it</button>
                      <button type="button" className={settingsLinkClass} disabled={busy} onClick={() => void run(() => api.discard(send.job_id))}>Don't send</button>
                    </div>
                  </div>
                )}
                {line.needs === "send" && (
                  <button type="button" className={settingsLinkClass} disabled={busy} onClick={() => void run(() => api.send(send.job_id))}>Send now</button>
                )}
                {line.needs === "unknown" && (
                  <div className="flex flex-wrap gap-2">
                    <button type="button" className={settingsLinkClass} disabled={busy} onClick={() => void run(() => api.checkAgain(send.job_id, newKey()))}>Check again</button>
                    <button type="button" className={settingsLinkClass} disabled={busy} onClick={() => void run(() => api.verdict(send.job_id, "sent", send.revision))}>It was sent</button>
                    <button type="button" className={settingsLinkClass} disabled={busy} onClick={() => void run(() => api.verdict(send.job_id, "not_sent", send.revision))}>It was not sent</button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {message && <p role="status" className="text-[10px] text-retro-text/70">{message}</p>}
      <details className="text-[10px]">
        <summary className="cursor-pointer text-retro-text/70">Details</summary>
        <div className="mt-1 flex flex-col gap-1">
          {connection?.account_label && <p>Account: {connection.account_label}</p>}
          {view.state === "off" && (
            <p>{item.profile_row ? `Turned off by the setup row ${item.profile_row}` : "This connector is no longer part of this setup"}{item.unavailable_reason ? ` (${item.unavailable_reason.replace(/_/g, " ")})` : ""}.</p>
          )}
          {item.scopes.length > 0 && (
            <div>
              <p>What Seraph asks {item.display_name} for:</p>
              <ul>{item.scopes.map((scope) => <li key={scope.scope}><code>{scope.scope}</code>: {scope.why}</li>)}</ul>
            </div>
          )}
          {item.data_classes.length > 0 && <p>What it can touch: {item.data_classes.map(dataClassWords).join(", ")}.</p>}
          {runningReads.map((read) => (
            <button key={read.job_id} type="button" className={settingsLinkClass} disabled={busy}
              onClick={() => void run(() => api.cancelRead(read.job_id), "Stopped. Nothing more will be read.")}>Stop the read in progress</button>
          ))}
          {disconnectable.map((value) => (
            <div key={value.connection_id} className="flex flex-wrap items-center gap-2">
              {disconnectable.length > 1 && (
                <span>{value === connection ? "This connection" : "An older connection"}{value.account_label ? ` (${value.account_label})` : ""}</span>
              )}
              <button type="button" className={settingsLinkClass} disabled={busy}
                aria-label={disconnectable.length > 1 && value !== connection ? "Disconnect the older connection" : "Disconnect"}
                onClick={() => void run(async () => {
                  const receipt = await api.disconnect(value.connection_id, value.revision);
                  setMessage(receipt.message);
                })}>Disconnect</button>
            </div>
          ))}
        </div>
      </details>
    </SettingsRow>
  );
}

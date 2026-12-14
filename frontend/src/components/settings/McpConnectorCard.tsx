import { useState } from "react";
import { SettingsRow, settingsActionClass, settingsLinkClass } from "./settingsLayout";
import { connectorsApi, ConnectorRequestError, type McpCard } from "../../lib/connectorsApi";
import { MCP_TAKE_OVER, MCP_TOOL_WORDS, dataClassWords, mcpCardView, mcpLeftOffLines } from "../../lib/connectorCopy";

/**
 * The Accounts card for one installed MCP server (#1309 slice 6, design §5).
 *
 * A view of the server, not a new path: its tools still run only through the
 * MCP settings, approvals and audit. Above the fold: the name, one status line
 * and at most one button. Choosing tools lists every tool the card can show;
 * each asks first, every time. A server added elsewhere (it offers every
 * tool) is taken over only after the card says what changes. Everything else
 * sits under a closed Details. The backend owns every check.
 */

type Api = typeof connectorsApi;

function failureText(failure: unknown): string {
  if (failure instanceof ConnectorRequestError) {
    if (failure.code === "mcp_server_packaged") return "Its package manages this server. Change it there. Nothing changed.";
    if (failure.code === "mcp_tool_not_listed") return "The server no longer lists one of those tools. Nothing changed.";
    if (failure.code === "mcp_capability_unavailable") return "MCP servers are turned off right now. Nothing changed.";
    return "That didn't work, and nothing changed. Try again.";
  }
  return "Seraph couldn't reach its backend. Nothing changed.";
}

export function McpConnectorCard({ card, onChanged, api = connectorsApi }: {
  card: McpCard;
  onChanged: () => void;
  api?: Api;
}) {
  const view = mcpCardView(card);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [choosing, setChoosing] = useState(false);
  const [confirmingTurnOn, setConfirmingTurnOn] = useState(false);
  const [picked, setPicked] = useState<Set<string>>(new Set());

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

  function openChooser() {
    setPicked(new Set(card.tools.filter((tool) => tool.allowed).map((tool) => tool.name)));
    setChoosing(true);
  }

  function primaryAction() {
    const kind = view.action?.kind;
    // A server added elsewhere offered every tool; say what changes before the card takes it over.
    if (kind === "turn_on" && !card.card_managed) setConfirmingTurnOn(true);
    else if (kind === "turn_on") void run(() => api.turnOnMcp(card.server));
    else if (kind === "check_again") void run(() => api.checkMcpAgain(card.server));
    else if (kind === "choose_tools" || kind === "change") openChooser();
  }

  function toggle(name: string, on: boolean) {
    setPicked((current) => {
      const next = new Set(current);
      if (on) next.add(name); else next.delete(name);
      return next;
    });
  }

  function save() {
    void run(async () => {
      await api.chooseMcpTools(card.server, card.tools.map((tool) => tool.name).filter((name) => picked.has(name)));
      setChoosing(false);
      setConfirmingTurnOn(false);
    }, "Saved.");
  }

  const action = view.action
    ? <button type="button" className={settingsActionClass} disabled={busy} onClick={primaryAction}>{view.action.label}</button>
    : undefined;

  return (
    <SettingsRow label={card.display_name} status={view.status} tone={view.tone} action={action}>
      {confirmingTurnOn && (
        <div role="group" aria-label="Turn on with the card" className="flex flex-col gap-1 text-[10px]">
          <p>{MCP_TAKE_OVER}</p>
          <div className="flex gap-2">
            <button type="button" className={settingsActionClass} disabled={busy}
              onClick={() => void run(async () => { await api.turnOnMcp(card.server); setConfirmingTurnOn(false); })}>Turn on with no tools</button>
            <button type="button" className={settingsLinkClass} onClick={() => setConfirmingTurnOn(false)}>Not now</button>
          </div>
        </div>
      )}
      {choosing && (
        <form aria-label="Choose tools" className="flex flex-col gap-1 text-[10px]"
          onSubmit={(event) => { event.preventDefault(); save(); }}>
          {!card.card_managed && <p>{MCP_TAKE_OVER}</p>}
          {card.tools.length === 0 && <p>The server hasn't listed any tools the card can show.</p>}
          {card.tools.map((tool) => (
            <label key={tool.name}>
              <input type="checkbox" checked={picked.has(tool.name)}
                onChange={(event) => toggle(tool.name, event.target.checked)} /> <code>{tool.name}</code>: {MCP_TOOL_WORDS}
            </label>
          ))}
          <div className="flex gap-2">
            <button type="submit" className={settingsActionClass} disabled={busy}>Allow these</button>
            <button type="button" className={settingsLinkClass} onClick={() => setChoosing(false)}>Not now</button>
          </div>
        </form>
      )}
      {message && <p role="status" className="text-[10px] text-retro-text/70">{message}</p>}
      <details className="text-[10px]">
        <summary className="cursor-pointer text-retro-text/70">Details</summary>
        <div className="mt-1 flex flex-col gap-1">
          <p>An MCP server. Seraph calls its tools only through your MCP settings, with your approvals and the audit log.</p>
          {card.packaged && <p>Managed by {card.package ?? "an installed package"}. Change it there.</p>}
          {card.state === "off_in_setup" && <p>MCP servers are off in this setup, so Seraph doesn't connect to it.</p>}
          {mcpLeftOffLines(card).map((line) => <p key={line}>{line}</p>)}
          {card.tools.length > 0 && (
            <p>{card.tools.length} {card.tools.length === 1 ? "tool" : "tools"} listed, {card.allowed_count} allowed.</p>
          )}
          {card.manifest.data_classes.length > 0 && (
            <p>What it can touch: {card.manifest.data_classes.map(dataClassWords).join(", ")}.</p>
          )}
        </div>
      </details>
    </SettingsRow>
  );
}

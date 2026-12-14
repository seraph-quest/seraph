import { useState } from "react";
import { SettingsRow, settingsActionClass, settingsLinkClass } from "./settingsLayout";
import { connectorsApi, ConnectorRequestError, type McpCard } from "../../lib/connectorsApi";
import { dataClassWords, mcpCardView, mcpToolWords } from "../../lib/connectorCopy";

/**
 * The Accounts card for one installed MCP server (#1309 slice 6, design §5).
 *
 * A view of the server, not a new path: its tools still run only through the
 * MCP settings, approvals and audit. Above the fold: the name, one status line
 * and at most one button. Choosing tools lists every tool the server showed,
 * each marked as a read or a send; a send asks every time. Everything else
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
    if (kind === "turn_on") void run(() => api.turnOnMcp(card.server));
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
    }, "Saved.");
  }

  const action = view.action
    ? <button type="button" className={settingsActionClass} disabled={busy} onClick={primaryAction}>{view.action.label}</button>
    : undefined;

  return (
    <SettingsRow label={card.display_name} status={view.status} tone={view.tone} action={action}>
      {choosing && (
        <form aria-label="Choose tools" className="flex flex-col gap-1 text-[10px]"
          onSubmit={(event) => { event.preventDefault(); save(); }}>
          {card.tools.length === 0 && <p>The server hasn't listed any tools.</p>}
          {card.tools.map((tool) => (
            <label key={tool.name}>
              <input type="checkbox" checked={picked.has(tool.name)}
                onChange={(event) => toggle(tool.name, event.target.checked)} /> <code>{tool.name}</code>: {mcpToolWords(tool.kind)}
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

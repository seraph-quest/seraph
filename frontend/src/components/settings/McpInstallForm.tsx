import { useState } from "react";
import { settingsActionClass } from "./settingsLayout";
import { connectorsApi } from "../../lib/connectorsApi";
import { MCP_INSTALLED, MCP_SERVER_NAME, mcpInstallFailure } from "../../lib/mcpInstall";

/**
 * "Add an MCP server" on Settings → Accounts (#1309 S6): a name and a URL.
 * The server is added off, with no tool allowed and no credential, so adding
 * it gives Seraph nothing; its card then offers **Turn on** and **Choose tools**.
 */
export function McpInstallForm({ onInstalled, api = connectorsApi }: {
  onInstalled: () => void;
  api?: typeof connectorsApi;
}) {
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);

  async function install() {
    if (busy) return;
    const trimmedName = name.trim();
    const trimmedUrl = url.trim();
    if (!MCP_SERVER_NAME.test(trimmedName) || !trimmedUrl) {
      setMessage("A name (letters, numbers, dots, dashes or underscores) and a URL are both needed.");
      return;
    }
    setBusy(true);
    setMessage(null);
    try {
      await api.installMcp(trimmedName, trimmedUrl);
      setName("");
      setUrl("");
      setMessage(MCP_INSTALLED);
      onInstalled();
    } catch (failure) {
      setMessage(mcpInstallFailure(failure));
    } finally {
      setBusy(false);
    }
  }

  const field = "border border-retro-text/20 bg-retro-bg px-1 py-0.5 text-retro-text";
  return (
    <details className="text-[10px]">
      <summary className="cursor-pointer text-retro-text/70">Add an MCP server</summary>
      <form aria-label="Add an MCP server" className="mt-1 flex flex-col gap-1"
        onSubmit={(event) => { event.preventDefault(); void install(); }}>
        <label className="flex flex-col gap-0.5">Name
          <input value={name} onChange={(event) => setName(event.target.value)} className={field} />
        </label>
        <label className="flex flex-col gap-0.5">URL
          <input value={url} onChange={(event) => setUrl(event.target.value)} className={field} />
        </label>
        <p>It starts off, with no tools allowed. Adding it gives Seraph nothing.</p>
        <div><button type="submit" className={settingsActionClass} disabled={busy}>Add MCP server</button></div>
        {message && <p role="status">{message}</p>}
      </form>
    </details>
  );
}

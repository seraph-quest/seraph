import { useCallback, useEffect, useRef, useState } from "react";
import { AccountsConnectorCard } from "./AccountsConnectorCard";
import { McpConnectorCard } from "./McpConnectorCard";
import { McpInstallForm } from "./McpInstallForm";
import { connectorsApi, type ConnectorItem, type McpCard } from "../../lib/connectorsApi";

/**
 * The SDK connectors on Settings → Accounts (#1309 slice 5, #1675): one
 * generic card per registered provider — migrated M1 entries (`gmail`,
 * `google_calendar`, `github`, `forgejo`, default enabled) and Python-native
 * SDK entries (`slack`, `m365`, default disabled until configured). Each
 * installed MCP server shows as its own card too (slice 6), and "Add an MCP
 * server" is the cockpit's way to add one: it starts off with no tool allowed.
 */
export function ConnectorAccounts({ api = connectorsApi }: { api?: typeof connectorsApi } = {}) {
  const [items, setItems] = useState<ConnectorItem[]>([]);
  const [cards, setCards] = useState<McpCard[]>([]);
  const [failed, setFailed] = useState(false);
  const generation = useRef(0);
  const refresh = useCallback(() => {
    const current = ++generation.current;
    // Each list refreshes on its own: one failing never hides the other.
    void Promise.allSettled([api.list(), api.mcpCards()]).then(([value, mcp]) => {
      if (current !== generation.current) return;
      if (value.status === "fulfilled") setItems(value.value.connectors);
      if (mcp.status === "fulfilled") setCards(Array.isArray(mcp.value?.cards) ? mcp.value.cards : []);
      setFailed(value.status === "rejected" || mcp.status === "rejected");
    });
  }, [api]);
  useEffect(() => {
    refresh();
    return () => { ++generation.current; };
  }, [refresh]);
  return (
    <>
      {failed && <p role="status" className="text-[10px] text-retro-text/70">Couldn't refresh connectors. Showing what Seraph last knew.</p>}
      {items.map((item) => <AccountsConnectorCard key={item.connector_id} item={item} onChanged={refresh} />)}
      {cards.map((card) => <McpConnectorCard key={card.server} card={card} onChanged={refresh} api={api} />)}
      <McpInstallForm onInstalled={refresh} api={api} />
    </>
  );
}

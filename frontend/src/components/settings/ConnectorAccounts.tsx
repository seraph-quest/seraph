import { useCallback, useEffect, useRef, useState } from "react";
import { AccountsConnectorCard } from "./AccountsConnectorCard";
import { connectorsApi, type ConnectorItem } from "../../lib/connectorsApi";

/**
 * The SDK connectors on Settings → Accounts (#1309 slice 5): one generic card
 * each. With no reviewed connector (today) it renders nothing.
 */
export function ConnectorAccounts() {
  const [items, setItems] = useState<ConnectorItem[]>([]);
  const [failed, setFailed] = useState(false);
  const generation = useRef(0);
  const refresh = useCallback(() => {
    const current = ++generation.current;
    connectorsApi.list().then((value) => {
      if (current === generation.current) { setItems(value.connectors); setFailed(false); }
    }).catch(() => { if (current === generation.current) setFailed(true); });
  }, []);
  useEffect(() => {
    refresh();
    return () => { ++generation.current; };
  }, [refresh]);
  if (failed && items.length === 0) return null;
  return (
    <>
      {failed && <p role="status" className="text-[10px] text-retro-text/70">Couldn't refresh connectors. Showing what Seraph last knew.</p>}
      {items.map((item) => <AccountsConnectorCard key={item.connector_id} item={item} onChanged={refresh} />)}
    </>
  );
}

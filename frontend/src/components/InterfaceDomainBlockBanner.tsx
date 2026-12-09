import { useEffect, useState } from "react";
import {
  INTERFACE_DOMAIN_BLOCKED_EVENT,
  interfaceDomainBlockLabel,
  isManagementOnlyBlock,
  requestInterfaceDomainRetry,
  type InterfaceDomain,
  type InterfaceDomainBlock,
} from "../lib/interfaceDomainBlock";

/**
 * Persistent banner for a blocked interface domain (#1208, D4): the settings,
 * HTTP or WebSocket interface answered its typed 503. It shows the server's own
 * state, reason and fix, one entry per domain (the latest block wins), and the
 * operator dismisses it. A blocked live chat connection is never retried
 * automatically (#1352): Reconnect (and Dismiss, which never leaves the
 * connection stranded) asks for one new connection, and a still blocked
 * interface closes it again and shows here again. Status, sign-in and composition repair stay reachable
 * on the backend, so the fix it names can always be carried out.
 *
 * A management-only backend (#1210) blocks every interface for one reason, and
 * only a restart with the Cordis runtime ends it. So it is one strip with the
 * server's fix that cannot be dismissed; Reload checks again after the restart.
 */
export function InterfaceDomainBlockBanner({ initial = [] }: { initial?: InterfaceDomainBlock[] }) {
  const [blocks, setBlocks] = useState<Partial<Record<InterfaceDomain, InterfaceDomainBlock>>>(
    () => Object.fromEntries(initial.map(block => [block.domain, block])));
  useEffect(() => {
    if (typeof window === "undefined") return () => {};
    const onBlock = (event: Event) => {
      const block = (event as CustomEvent<InterfaceDomainBlock>).detail;
      if (block) setBlocks(current => ({ ...current, [block.domain]: block }));
    };
    window.addEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, onBlock);
    return () => window.removeEventListener(INTERFACE_DOMAIN_BLOCKED_EVENT, onBlock);
  }, []);
  const entries = Object.values(blocks).filter((block): block is InterfaceDomainBlock => Boolean(block));
  if (entries.length === 0) return null;
  const managementOnly = entries.find(isManagementOnlyBlock);
  if (managementOnly) {
    return <section role="alert" aria-label="Seraph is management-only" className="cockpit-hint-strip">
      <span className="cockpit-hint-chip">
        {managementOnly.recovery ?? `Seraph is running management-only: ${managementOnly.reason}`}
      </span>
      <button type="button" className="cockpit-hint-chip" onClick={() => window.location.reload()}>Reload</button>
    </section>;
  }
  return <section role="alert" aria-label="Interface unavailable" className="cockpit-hint-strip">
    {entries.map(block => <span key={block.domain} className="cockpit-hint-chip">
      {interfaceDomainBlockLabel(block)}{block.recovery ? ` · fix: ${block.recovery}` : ""}
    </span>)}
    {blocks["seraph.websocket.v1"] ? <button type="button" className="cockpit-hint-chip" onClick={() => {
      setBlocks(current => {
        const next = { ...current };
        delete next["seraph.websocket.v1"];
        return next;
      });
      requestInterfaceDomainRetry("seraph.websocket.v1");
    }}>Reconnect</button> : null}
    <button type="button" className="cockpit-hint-chip" onClick={() => {
      // Dismissing never strands a live connection (#1352): a dismissed WebSocket block is
      // retried once, exactly like Reconnect; a still blocked interface shows here again.
      const retry = Boolean(blocks["seraph.websocket.v1"]);
      setBlocks({});
      if (retry) requestInterfaceDomainRetry("seraph.websocket.v1");
    }}>Dismiss</button>
  </section>;
}

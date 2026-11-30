import { useEffect, useState } from "react";
import {
  INTERFACE_DOMAIN_BLOCKED_EVENT,
  interfaceDomainBlockLabel,
  type InterfaceDomain,
  type InterfaceDomainBlock,
} from "../lib/interfaceDomainBlock";

/**
 * Persistent banner for a blocked interface domain (#1208, D4): the settings,
 * HTTP or WebSocket interface answered its typed 503. It shows the server's own
 * state, reason and fix, one entry per domain (the latest block wins), and the
 * operator dismisses it. Status, sign-in and composition repair stay reachable
 * on the backend, so the fix it names can always be carried out.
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
  return <section role="alert" aria-label="Interface unavailable" className="cockpit-hint-strip">
    {entries.map(block => <span key={block.domain} className="cockpit-hint-chip">
      {interfaceDomainBlockLabel(block)}{block.recovery ? ` · fix: ${block.recovery}` : ""}
    </span>)}
    <button type="button" className="cockpit-hint-chip" onClick={() => setBlocks({})}>Dismiss</button>
  </section>;
}

import { cloneElement, createContext, isValidElement, useCallback, useContext, useEffect, useRef, useState } from "react";
import type { ReactNode, Ref, RefObject } from "react";
import { settingsAnchorId } from "../../lib/settingsNavigation";

/**
 * Shared Settings layout pieces (#1280 PR 3): a one-line status row and a
 * closed fold. Every panel that adopts the new pattern draws from these.
 */

export type SettingsTone = "good" | "warn" | "bad" | "off";

const DOT: Record<SettingsTone, string> = {
  good: "bg-green-400",
  warn: "bg-yellow-400",
  bad: "bg-red-400",
  // A hollow ring in the text colour, so "off" stays visible in the light theme too.
  off: "border border-current opacity-60",
};

export const settingsActionClass =
  "border border-retro-highlight px-3 py-1 text-[10px] uppercase tracking-wider text-retro-highlight disabled:border-retro-text/20 disabled:text-retro-text/30";
export const settingsLinkClass = "text-[10px] underline text-retro-text/70 hover:text-retro-text disabled:opacity-40";

/** One row: a name, a plain status, at most one action, and optional content below. */
export function SettingsRow({
  label, status, detail, tone, action, statusTestId, children,
}: {
  label: string;
  status: string;
  detail?: ReactNode;
  tone: SettingsTone;
  action?: ReactNode;
  statusTestId?: string;
  children?: ReactNode;
}) {
  return (
    <section aria-label={label} className="flex flex-col gap-2 border border-retro-text/15 px-3 py-2">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="flex min-w-0 items-start gap-2">
          <span aria-hidden="true" data-tone={tone} className={`mt-1 h-2 w-2 flex-shrink-0 rounded-full ${DOT[tone]}`} />
          <div className="flex min-w-0 flex-col gap-0.5">
            <div className="text-[10px] uppercase tracking-wider text-retro-text/60">{label}</div>
            <div role="status" className="text-[11px] text-retro-text" data-testid={statusTestId}>{status}</div>
            {detail && (typeof detail === "string" ? <p className="text-[10px] text-retro-text/70">{detail}</p> : detail)}
          </div>
        </div>
        {action && <div className="flex-shrink-0">{action}</div>}
      </div>
      {children}
    </section>
  );
}

/**
 * A closed fold on the Diagnostics tab. Its content mounts on first open, so
 * nothing inside fetches until the operator (or a deep link) opens it. A deep
 * link whose target is this fold's anchor opens it.
 */
export function SettingsFold({
  anchor, title, openAnchor, children,
}: {
  anchor: string;
  title: string;
  /** DOM id a deep link is bringing into view, if any. */
  openAnchor?: string | null;
  children: ReactNode;
}) {
  const elementId = settingsAnchorId(anchor);
  const [open, setOpen] = useState(() => openAnchor === elementId);
  const [opened, setOpened] = useState(open);
  useEffect(() => {
    if (openAnchor === elementId) { setOpen(true); setOpened(true); }
  }, [openAnchor, elementId]);
  return (
    <details id={elementId} data-settings-anchor={anchor} open={open} className="border border-retro-text/10 px-2 py-1">
      <summary
        className="cursor-pointer text-[10px] uppercase tracking-wider text-retro-text/70"
        onClick={(event) => {
          event.preventDefault();
          setOpen((current) => !current);
          setOpened(true);
        }}
      >
        {title}
      </summary>
      {opened && <div className="mt-2 flex flex-col gap-2">{children}</div>}
    </details>
  );
}

/**
 * A closed "Details" fold inside an Accounts card (#1280 PR 4). Its content
 * stays mounted, because the card's status line is computed from the same
 * reads; it is only folded away until the operator (or the card's primary
 * button) opens it.
 */
export function SettingsDetails({ open, onToggle, label, summary = "Details", summaryRef, testId, children }: {
  open: boolean;
  summaryRef?: Ref<HTMLElement>;
  onToggle: (open: boolean) => void;
  /** Accessible name, so seven "Details" in one tab stay distinguishable. */
  label?: string;
  /** Visible words on the toggle; "Details" unless the fold stands outside a card. */
  summary?: string;
  testId?: string;
  children: ReactNode;
}) {
  return (
    <details
      open={open}
      data-testid={testId}
      className="text-[10px]"
      // The browser can open it on its own (find in page); keep the state in step.
      onToggle={(event) => { if (event.currentTarget.open !== open) onToggle(event.currentTarget.open); }}
    >
      <summary
        ref={summaryRef}
        className="cursor-pointer text-retro-text/70"
        aria-label={label}
        onClick={(event) => {
          event.preventDefault();
          onToggle(!open);
        }}
      >
        {summary}
      </summary>
      <div className="mt-2 flex flex-col gap-3">{children}</div>
    </details>
  );
}

/**
 * Set by a Settings group while a deep link is bringing it into view: the
 * link's request number, so a repeated link opens the card again. A card in
 * that group opens its Details, the way SettingsFold opens for openAnchor.
 */
export const SettingsDeepLinkContext = createContext<number | null>(null);

/** The current deep-link target, shared with the groups that may match it. */
export const SettingsAnchorTargetContext = createContext<{ count: number; elementId: string } | null>(null);

/**
 * A card whose last read or action failed keeps its last-known line but must not
 * look current: it turns amber and says so (#1280 PR 4).
 */
export const CARD_MAYBE_STALE = "Something didn't go through, so this may be out of date. The reason is under Details.";

export function markMaybeStale<T extends { tone: SettingsTone; detail?: string }>(card: T): T {
  return { ...card, tone: card.tone === "bad" ? "bad" : "warn", detail: CARD_MAYBE_STALE };
}

/** Open state of a card's Details, plus a way to open it and focus a field in it. */
export interface CardDetails {
  open: boolean;
  setOpen: (open: boolean) => void;
  /** Open Details and move focus to the element with this DOM id. */
  reveal: (focusId?: string) => void;
  /** The Details toggle; focus falls back to it when the target can't take focus. */
  summaryRef: RefObject<HTMLElement | null>;
}

export function useCardDetails(): CardDetails {
  const [open, setOpen] = useState(false);
  const [focusId, setFocusId] = useState<string | null>(null);
  const summaryRef = useRef<HTMLElement | null>(null);
  const deepLink = useContext(SettingsDeepLinkContext);
  useEffect(() => {
    if (deepLink !== null) setOpen(true);
  }, [deepLink]);
  useEffect(() => {
    if (!open || !focusId) return;
    const target = document.getElementById(focusId);
    target?.focus();
    // A disabled or missing target would drop focus to the page; keep it on the card.
    if (!target || document.activeElement !== target) summaryRef.current?.focus();
    setFocusId(null);
  }, [open, focusId]);
  const reveal = useCallback((id?: string) => {
    setOpen(true);
    if (id) setFocusId(id);
  }, []);
  return { open, setOpen, reveal, summaryRef };
}

/**
 * Button words several cards share get the card's name, so a screen reader's
 * button list says which card each one acts on ("Set up Forgejo"). The visible
 * words stay first in the name.
 */
const SHARED_CARD_BUTTONS: Record<string, (label: string) => string> = {
  "Try again": (label) => `Try again for ${label}`,
  "Set up": (label) => `Set up ${label}`,
  "Review": (label) => `Review ${label}`,
  "Review setup": (label) => `Review setup for ${label}`,
};

function namedAction(action: ReactNode, label: string): ReactNode {
  if (!isValidElement<{ children?: unknown; "aria-label"?: string }>(action)) return action;
  const text = action.props.children;
  const name = typeof text === "string" ? SHARED_CARD_BUTTONS[text] : undefined;
  if (!name || action.props["aria-label"]) return action;
  return cloneElement(action, { "aria-label": name(label) });
}

/**
 * One Accounts card (#1280 PR 4, design section 3): the service name, one plain
 * status line, at most one button, and everything else under a closed Details.
 */
export function AccountCard({
  label, status, tone, detail, action, details, body, statusTestId, detailsTestId, children,
}: {
  label: string;
  status: string;
  tone: SettingsTone;
  detail?: ReactNode;
  action?: ReactNode;
  details: CardDetails;
  /** What the design keeps on top besides the status: a short list such as one row per workflow. */
  body?: ReactNode;
  statusTestId?: string;
  detailsTestId?: string;
  children: ReactNode;
}) {
  return (
    <SettingsRow label={label} status={status} tone={tone} detail={detail} action={namedAction(action, label)} statusTestId={statusTestId}>
      {body}
      <SettingsDetails open={details.open} onToggle={details.setOpen} label={`${label} details`} summaryRef={details.summaryRef} testId={detailsTestId}>{children}</SettingsDetails>
    </SettingsRow>
  );
}

/**
 * A card read failed after an earlier one succeeded: keep the last line seen,
 * say so, and offer Try again (#1280, Automation cards).
 */
export const CARD_LAST_SEEN = "Seraph can't refresh this right now. This is the last state it saw.";

/**
 * One card's state, computed by a pure function from the panel's own reads.
 * `action` is the one button's words: it either re-reads (`retry`) or opens
 * Details on the control with the DOM id `reveal`. It never saves.
 */
export interface CardState<Kind extends string = string> {
  kind: Kind;
  status: string;
  tone: SettingsTone;
  detail?: string;
  action?: string;
  reveal?: string;
  retry?: boolean;
}

export function markLastSeen<T extends CardState>(card: T): T {
  return { ...card, tone: card.tone === "bad" ? "bad" : "warn", detail: CARD_LAST_SEEN, action: "Try again", reveal: undefined, retry: true };
}

/**
 * The card's one button: Try again re-reads; any other only opens Details and
 * steps aside. `disabled` holds it while the panel is already reading or
 * saving, so a late read can't land after a save. `beforeReveal` lets the panel
 * change what Details shows (a view change, never a save) before it opens.
 */
export function cardButton(
  card: CardState,
  details: CardDetails,
  onRetry: () => void,
  options: { disabled?: boolean; beforeReveal?: () => void } = {},
): ReactNode {
  if (!card.action) return null;
  if (card.retry) {
    return <button type="button" className={settingsActionClass} disabled={options.disabled} onClick={onRetry}>{card.action}</button>;
  }
  if (details.open) return null;
  const reveal = () => {
    options.beforeReveal?.();
    details.reveal(card.reveal);
  };
  return <button type="button" className={settingsActionClass} disabled={options.disabled} onClick={reveal}>{card.action}</button>;
}

/**
 * One old tab's content inside a merged tab (#1280 PR 2). The anchor keeps the
 * old deep link working; the heading is added only where the moved panel does
 * not already carry the old tab's name. A deep link to the anchor opens the
 * Details of the cards inside.
 */
export function SettingsGroup({ anchor, title, children }: { anchor: string; title?: string; children: ReactNode }) {
  const target = useContext(SettingsAnchorTargetContext);
  const deepLink = target?.elementId === settingsAnchorId(anchor) ? target.count : null;
  return (
    <SettingsDeepLinkContext.Provider value={deepLink}>
    <section id={settingsAnchorId(anchor)} data-settings-anchor={anchor} aria-label={title} className="flex flex-col gap-4 empty:hidden">
      {title && (
        <div className="px-1 text-[10px] uppercase tracking-wider text-retro-border font-bold">{title}</div>
      )}
      {children}
    </section>
    </SettingsDeepLinkContext.Provider>
  );
}

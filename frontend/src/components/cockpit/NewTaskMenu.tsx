import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, Ref } from "react";

import { API_URL } from "../../config/constants";
import { apiFetch } from "../../lib/api";
import { Button, EmptyState, LoadState } from "../ui";
import type { LoadStatus } from "../ui";
import "./NewTaskMenu.css";

/** One kind of task, as GET /api/work-board/task-types reports it (#1368). */
export interface TaskTypeItem {
  id: string;
  label: string;
  description: string;
  capability_id: string | null;
  available: boolean;
  unavailable_reason: string | null;
}

export const TASK_TYPES_PATH = "/api/work-board/task-types";
export const UNSUPPORTED_TASK_TYPE_REASON = "This version of the app can't open this kind of task yet.";

function parseItem(value: unknown): TaskTypeItem | null {
  if (!value || typeof value !== "object") return null;
  const item = value as Record<string, unknown>;
  if (typeof item.id !== "string" || !item.id || typeof item.label !== "string" || !item.label.trim()) return null;
  if (typeof item.description !== "string" || typeof item.available !== "boolean") return null;
  const capability = typeof item.capability_id === "string" ? item.capability_id : null;
  const reason = typeof item.unavailable_reason === "string" && item.unavailable_reason.trim() ? item.unavailable_reason : null;
  return { id: item.id, label: item.label, description: item.description, capability_id: capability, available: item.available, unavailable_reason: reason };
}

/** The list the server sent, or null when the answer is not a task-type list. */
export function parseTaskTypes(payload: unknown): TaskTypeItem[] | null {
  if (!payload || typeof payload !== "object") return null;
  const list = (payload as { task_types?: unknown }).task_types;
  if (!Array.isArray(list)) return null;
  const seen = new Set<string>();
  const items: TaskTypeItem[] = [];
  for (const raw of list) {
    const item = parseItem(raw);
    if (!item || seen.has(item.id)) continue;
    seen.add(item.id);
    items.push(item);
  }
  return items;
}

export interface NewTaskMenuProps {
  /** Ids this cockpit has a form for; any other id is listed but cannot be chosen. */
  supported: ReadonlySet<string>;
  /** Opens the form for the chosen kind. Focus is on the New task button when it runs. */
  onChoose: (id: string) => void;
  /** The New task button, so a form can return focus to it. */
  buttonRef?: Ref<HTMLButtonElement>;
}

/**
 * One "New task" button whose menu lists the kinds of task the server reports
 * (#1368). A kind that can't be started now is shown with its reason and
 * cannot be chosen. Arrow keys, Home and End move; Enter or Space chooses;
 * Escape closes and returns focus to the button.
 */
export function NewTaskMenu({ supported, onChoose, buttonRef }: NewTaskMenuProps) {
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<LoadStatus>("loading");
  const [items, setItems] = useState<TaskTypeItem[]>([]);
  const ownButtonRef = useRef<HTMLButtonElement | null>(null);
  const popupRef = useRef<HTMLDivElement | null>(null);
  const itemRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const focusOnOpen = useRef<"first" | "last" | null>(null);
  const requestRef = useRef(0);
  const baseId = useId();
  const menuId = `${baseId}-menu`;

  const load = useCallback(async () => {
    const request = ++requestRef.current;
    setStatus("loading");
    try {
      const response = await apiFetch(`${API_URL}${TASK_TYPES_PATH}`);
      const payload: unknown = await response.json().catch(() => null);
      if (request !== requestRef.current) return;
      const parsed = response.ok ? parseTaskTypes(payload) : null;
      if (parsed === null) {
        setStatus("error");
        return;
      }
      setItems(parsed);
      setStatus(parsed.length ? "ready" : "empty");
    } catch {
      if (request === requestRef.current) setStatus("error");
    }
  }, []);

  useEffect(() => {
    void load();
    return () => { requestRef.current += 1; };
  }, [load]);

  const setButton = useCallback((node: HTMLButtonElement | null) => {
    ownButtonRef.current = node;
    if (typeof buttonRef === "function") buttonRef(node);
    else if (buttonRef) (buttonRef as { current: HTMLButtonElement | null }).current = node;
  }, [buttonRef]);

  const close = useCallback((returnFocus: boolean) => {
    setOpen(false);
    if (returnFocus) ownButtonRef.current?.focus();
  }, []);

  // Close on a press outside the button and the menu.
  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as Node | null;
      if (target && (popupRef.current?.contains(target) || ownButtonRef.current?.contains(target))) return;
      setOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    return () => document.removeEventListener("mousedown", onPointerDown);
  }, [open]);

  // Move focus into the menu once it is drawn and ready.
  useEffect(() => {
    if (!open || status !== "ready" || !focusOnOpen.current) return;
    const nodes = itemRefs.current.filter((node): node is HTMLButtonElement => Boolean(node));
    const target = focusOnOpen.current === "last" ? nodes[nodes.length - 1] : nodes[0];
    focusOnOpen.current = null;
    target?.focus();
  }, [open, status, items]);

  const openMenu = (focus: "first" | "last") => {
    focusOnOpen.current = focus;
    setOpen(true);
  };

  const onButtonKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      openMenu(event.key === "ArrowUp" ? "last" : "first");
    } else if (event.key === "Escape" && open) {
      event.preventDefault();
      close(true);
    }
  };

  const choosable = (item: TaskTypeItem) => item.available && supported.has(item.id);
  const reasonFor = (item: TaskTypeItem) =>
    !item.available ? item.unavailable_reason ?? "You can't start this kind of task right now." : supported.has(item.id) ? null : UNSUPPORTED_TASK_TYPE_REASON;

  const choose = (item: TaskTypeItem) => {
    if (!choosable(item)) return;
    close(true);
    onChoose(item.id);
  };

  const onMenuKeyDown = (event: ReactKeyboardEvent<HTMLElement>) => {
    const nodes = itemRefs.current.filter((node): node is HTMLButtonElement => Boolean(node));
    const index = nodes.findIndex((node) => node === document.activeElement);
    let next: number | null = null;
    if (event.key === "ArrowDown") next = index < 0 ? 0 : (index + 1) % nodes.length;
    else if (event.key === "ArrowUp") next = index < 0 ? nodes.length - 1 : (index - 1 + nodes.length) % nodes.length;
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = nodes.length - 1;
    else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      close(true);
      return;
    } else if (event.key === "Tab") {
      close(false);
      return;
    } else if (event.key === "Enter" || event.key === " ") {
      // Handled here so a key press never also fires the button's own click.
      const item = index >= 0 ? items[index] : undefined;
      if (item) {
        event.preventDefault();
        choose(item);
      }
      return;
    }
    if (next !== null && nodes.length) {
      event.preventDefault();
      nodes[next]?.focus();
    }
  };

  itemRefs.current = [];

  return (
    <div className="new-task-menu">
      <Button
        ref={setButton}
        variant="primary"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        onClick={() => (open ? close(false) : openMenu("first"))}
        onKeyDown={onButtonKeyDown}
      >
        New task
      </Button>
      {open && (
        <div ref={popupRef} className="new-task-menu-popup" onKeyDown={onMenuKeyDown}>
          <LoadState
            state={status}
            loading="Loading the kinds of task you can start…"
            error="The list of tasks you can start didn't load."
            onRetry={() => void load()}
            empty={<EmptyState title="No kinds of task are offered right now" titleLevel={3}>Seraph reported none. Check Settings, then open this menu again.</EmptyState>}
          >
            <ul id={menuId} role="menu" aria-label="New task" className="new-task-menu-list">
              {items.map((item, index) => {
                const reason = reasonFor(item);
                const labelId = `${baseId}-label-${index}`;
                const descriptionId = `${baseId}-description-${index}`;
                return (
                  <li key={item.id} role="none">
                    <button
                      ref={(node) => { itemRefs.current[index] = node; }}
                      type="button"
                      role="menuitem"
                      tabIndex={-1}
                      className="new-task-menu-item"
                      aria-labelledby={labelId}
                      aria-describedby={descriptionId}
                      aria-disabled={reason ? true : undefined}
                      data-task-type={item.id}
                      onClick={() => choose(item)}
                    >
                      <span id={labelId} className="new-task-menu-label">{item.label}</span>
                      <span id={descriptionId} className="new-task-menu-description">
                        {item.description}
                        {reason ? <span className="new-task-menu-reason"> {reason}</span> : null}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </LoadState>
        </div>
      )}
    </div>
  );
}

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
 * cannot be chosen. The list is read on mount and again each time the menu
 * opens, so availability is current; a list already shown stays on screen
 * while it is read again, and stays if that read fails. Arrow keys, Home and
 * End move; Enter (on key down) or Space (on key up, so its click never lands
 * on New task) chooses; Escape closes and returns focus to the button; Tab
 * closes the menu and moves on from New task. The menu opens toward the side
 * of the button with more room.
 */
export function NewTaskMenu({ supported, onChoose, buttonRef }: NewTaskMenuProps) {
  const [open, setOpen] = useState(false);
  const [status, setStatus] = useState<LoadStatus>("loading");
  const [items, setItems] = useState<TaskTypeItem[]>([]);
  const ownButtonRef = useRef<HTMLButtonElement | null>(null);
  const popupRef = useRef<HTMLDivElement | null>(null);
  // True once a list (possibly empty) has been shown, so a reload keeps it.
  const shownRef = useRef(false);
  const focusOnOpen = useRef<"first" | "last" | null>(null);
  const requestRef = useRef(0);
  const controllerRef = useRef<AbortController | null>(null);
  const [align, setAlign] = useState<"start" | "end">("start");
  const baseId = useId();
  const menuId = `${baseId}-menu`;

  const load = useCallback(async (keepShown = false) => {
    const request = ++requestRef.current;
    // One request at a time: a newer read supersedes and aborts the older one.
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    // A list already on screen stays there while it is read again, and stays
    // if that read fails; the error is shown only when there is no list yet.
    const kept = keepShown && shownRef.current;
    if (!kept) setStatus("loading");
    const fail = () => {
      if (request !== requestRef.current || kept) return;
      shownRef.current = false;
      setStatus("error");
    };
    try {
      const response = await apiFetch(`${API_URL}${TASK_TYPES_PATH}`, { signal: controller.signal });
      const payload: unknown = await response.json().catch(() => null);
      if (request !== requestRef.current) return;
      const parsed = response.ok ? parseTaskTypes(payload) : null;
      if (parsed === null) {
        fail();
        return;
      }
      shownRef.current = true;
      setItems(parsed);
      setStatus(parsed.length ? "ready" : "empty");
    } catch {
      fail();
    }
  }, []);

  useEffect(() => {
    void load();
    return () => {
      requestRef.current += 1;
      controllerRef.current?.abort();
    };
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

  const menuItems = () => Array.from(popupRef.current?.querySelectorAll<HTMLButtonElement>('[role="menuitem"]') ?? []);

  // Move focus into the menu once it is drawn and ready.
  useEffect(() => {
    if (!open || status !== "ready" || !focusOnOpen.current) return;
    const nodes = menuItems();
    const target = focusOnOpen.current === "last" ? nodes[nodes.length - 1] : nodes[0];
    focusOnOpen.current = null;
    target?.focus();
  }, [open, status, items]);

  // Open toward the side of the button with more room inside its scroll
  // container (or the window), since the Work header wraps.
  const measureAlign = (): "start" | "end" => {
    const button = ownButtonRef.current;
    if (!button) return "start";
    const rect = button.getBoundingClientRect();
    let left = 0;
    let right = window.innerWidth || document.documentElement.clientWidth;
    for (let node = button.parentElement; node; node = node.parentElement) {
      if (/(auto|scroll|hidden|clip)/.test(window.getComputedStyle(node).overflowX)) {
        const box = node.getBoundingClientRect();
        left = box.left;
        right = box.right;
        break;
      }
    }
    return right - rect.left >= rect.right - left ? "start" : "end";
  };

  const openMenu = (focus: "first" | "last") => {
    focusOnOpen.current = focus;
    setAlign(measureAlign());
    setOpen(true);
    void load(true);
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

  const focusedItem = (nodes: HTMLButtonElement[], index: number) =>
    index >= 0 ? items.find((item) => item.id === nodes[index]?.dataset.taskType) : undefined;

  const onMenuKeyDown = (event: ReactKeyboardEvent<HTMLElement>) => {
    const nodes = menuItems();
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
      // Not prevented: the menu closes and Tab moves on from New task.
      close(true);
      return;
    } else if (event.key === "Enter") {
      // Handled here, and its default prevented, so Enter never also clicks.
      const item = focusedItem(nodes, index);
      if (item) {
        event.preventDefault();
        choose(item);
      }
      return;
    } else if (event.key === " ") {
      // Space chooses on key up (below). Preventing its key-down default stops
      // the item's own click; choosing on key up means the click a browser
      // sends on Space release never lands on New task after focus moves there.
      if (index >= 0) event.preventDefault();
      return;
    }
    if (next !== null && nodes.length) {
      event.preventDefault();
      nodes[next]?.focus();
    }
  };

  const onMenuKeyUp = (event: ReactKeyboardEvent<HTMLElement>) => {
    if (event.key !== " ") return;
    const nodes = menuItems();
    const item = focusedItem(nodes, nodes.findIndex((node) => node === document.activeElement));
    if (!item) return;
    event.preventDefault();
    choose(item);
  };

  return (
    <div className="new-task-menu">
      {/* aria-controls names the popup wrapper, which exists whenever the menu is
          open; the role="menu" list inside it is drawn only once a list is ready. */}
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
        <div ref={popupRef} id={menuId} className="new-task-menu-popup" data-align={align} onKeyDown={onMenuKeyDown} onKeyUp={onMenuKeyUp}>
          <LoadState
            state={status}
            loading="Loading the kinds of task you can start…"
            error="The list of tasks you can start didn't load."
            onRetry={() => void load()}
            empty={<EmptyState title="No kinds of task are offered right now" titleLevel={3}>Seraph reported none. Check Settings, then open this menu again.</EmptyState>}
          >
            <ul role="menu" aria-label="New task" className="new-task-menu-list">
              {items.map((item, index) => {
                const reason = reasonFor(item);
                const labelId = `${baseId}-label-${index}`;
                const descriptionId = `${baseId}-description-${index}`;
                return (
                  <li key={item.id} role="none">
                    <button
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

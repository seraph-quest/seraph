import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import {
  DOCK_PANEL_STORAGE_KEY,
  DockAnchor,
  DockablePanel,
  clampDockLayout,
  defaultDockLayout,
  loadDockLayout,
  measureTopMarginPx,
} from "./DockablePanel";

describe("DockablePanel", () => {
  const originalStorageDesc = Object.getOwnPropertyDescriptor(window, "localStorage");
  const store = new Map<string, string>();

  beforeEach(() => {
    store.clear();
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      value: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => { store.set(k, String(v)); },
        removeItem: (k: string) => { store.delete(k); },
        clear: () => { store.clear(); },
        key: (i: number) => Array.from(store.keys())[i] ?? null,
        get length() { return store.size; },
      },
    });
    Object.defineProperty(window, "innerWidth", { value: 1280, configurable: true, writable: true });
    Object.defineProperty(window, "innerHeight", { value: 800, configurable: true, writable: true });
  });

  afterEach(() => {
    if (originalStorageDesc) {
      Object.defineProperty(window, "localStorage", originalStorageDesc);
    }
  });

  it("defaults to right-docked layout and clamps corrupt localStorage safely", () => {
    const def = defaultDockLayout(1280, 800);
    expect(def.anchor).toBe(DockAnchor.Right);
    expect(def.width).toBeGreaterThanOrEqual(340);
    expect(def.width).toBeLessThanOrEqual(720);

    window.localStorage.setItem(DOCK_PANEL_STORAGE_KEY, "{not valid json");
    expect(loadDockLayout(1280, 800)).toEqual(def);

    window.localStorage.setItem(
      DOCK_PANEL_STORAGE_KEY,
      JSON.stringify({ anchor: "invalid", width: 9999 }),
    );
    expect(loadDockLayout(1280, 800)).toEqual(def);

    const clamped = clampDockLayout(
      { anchor: DockAnchor.Floating, width: 9999, height: 100, x: -500, y: 0, collapsed: false },
      1000,
      700,
    );
    expect(clamped.width).toBe(720);
    expect(clamped.height).toBe(340);
    expect(clamped.x).toBeGreaterThanOrEqual(12);
    expect(clamped.y).toBeGreaterThanOrEqual(68);
  });

  it("cycles anchors Right -> Left -> Floating -> Right and collapses to pill", () => {
    render(
      <DockablePanel ariaLabel="Seraph Chat">
        <div>Chat Body</div>
      </DockablePanel>,
    );

    const panel = screen.getByTestId("dockable-companion-panel");
    expect(panel.getAttribute("data-dock-anchor")).toBe(DockAnchor.Right);

    const cycleBtn = screen.getByTestId("dock-anchor-cycle");
    fireEvent.click(cycleBtn);
    expect(panel.getAttribute("data-dock-anchor")).toBe(DockAnchor.Left);

    fireEvent.click(cycleBtn);
    expect(panel.getAttribute("data-dock-anchor")).toBe(DockAnchor.Floating);

    fireEvent.click(cycleBtn);
    expect(panel.getAttribute("data-dock-anchor")).toBe(DockAnchor.Right);

    fireEvent.click(screen.getByTestId("dock-collapse-btn"));
    expect(screen.queryByTestId("dockable-companion-panel")).toBeNull();
    const pill = screen.getByTestId("dock-collapsed-pill");
    fireEvent.click(pill);
    expect(screen.getByTestId("dockable-companion-panel")).toBeTruthy();
  });

  it("drags to float, snaps to left edge when released near left, and double-click resets", () => {
    render(
      <DockablePanel ariaLabel="Seraph Chat">
        <div>Chat Body</div>
      </DockablePanel>,
    );

    const handle = screen.getByTestId("dock-drag-handle");
    fireEvent.pointerDown(handle, { pointerId: 1, button: 0, clientX: 900, clientY: 80 });
    fireEvent.pointerMove(handle, { pointerId: 1, clientX: 500, clientY: 160 });
    fireEvent.pointerUp(handle, { pointerId: 1, clientX: 500, clientY: 160 });
    expect(screen.getByTestId("dockable-companion-panel").getAttribute("data-dock-anchor")).toBe(
      DockAnchor.Floating,
    );

    fireEvent.pointerDown(handle, { pointerId: 2, button: 0, clientX: 500, clientY: 160 });
    fireEvent.pointerMove(handle, { pointerId: 2, clientX: 20, clientY: 160 });
    fireEvent.pointerUp(handle, { pointerId: 2, clientX: 20, clientY: 160 });
    expect(screen.getByTestId("dockable-companion-panel").getAttribute("data-dock-anchor")).toBe(
      DockAnchor.Left,
    );

    fireEvent.doubleClick(handle);
    expect(screen.getByTestId("dockable-companion-panel").getAttribute("data-dock-anchor")).toBe(
      DockAnchor.Right,
    );
  });

  it("falls back to non-floating layout on compact <=860px viewports and keeps headerLeading visible", () => {
    Object.defineProperty(window, "innerWidth", { value: 640, configurable: true, writable: true });
    render(
      <DockablePanel ariaLabel="Seraph Chat" headerLeading={<span>Seraph Status</span>}>
        <div>Compact Body</div>
      </DockablePanel>,
    );
    expect(screen.queryByTestId("dock-drag-handle")).toBeNull();
    expect(screen.getByText("Seraph Status")).toBeTruthy();
    expect(screen.getByText("Compact Body")).toBeTruthy();
  });

  it("reverts drag cleanly on pointercancel without persisting snap", () => {
    render(
      <DockablePanel ariaLabel="Seraph Chat">
        <div>Chat Body</div>
      </DockablePanel>,
    );
    const handle = screen.getByTestId("dock-drag-handle");
    fireEvent.pointerDown(handle, { pointerId: 3, button: 0, clientX: 900, clientY: 80 });
    fireEvent.pointerMove(handle, { pointerId: 3, clientX: 20, clientY: 160 });
    fireEvent.pointerCancel(handle, { pointerId: 3, clientX: 20, clientY: 160 });
    expect(screen.getByTestId("dockable-companion-panel").getAttribute("data-dock-anchor")).toBe(
      DockAnchor.Right,
    );
  });

  it("dynamically measures .px-topbar bottom + 8px and updates on ResizeObserver and window resize (#1773)", () => {
    expect(measureTopMarginPx()).toBe(68);

    const topbar = document.createElement("header");
    topbar.className = "px-topbar";
    let topbarBottom = 104;
    topbar.getBoundingClientRect = () =>
      ({
        top: 0,
        left: 0,
        right: 980,
        bottom: topbarBottom,
        width: 980,
        height: topbarBottom,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      }) as DOMRect;
    document.body.appendChild(topbar);

    let resizeCallback: ResizeObserverCallback | null = null;
    const originalRO = globalThis.ResizeObserver;
    class FakeResizeObserver {
      constructor(cb: ResizeObserverCallback) {
        resizeCallback = cb;
      }
      observe() {}
      unobserve() {}
      disconnect() {}
    }
    globalThis.ResizeObserver = FakeResizeObserver as unknown as typeof ResizeObserver;

    try {
      render(
        <DockablePanel ariaLabel="Seraph Chat">
          <div>Chat Body</div>
        </DockablePanel>,
      );

      const panel = screen.getByTestId("dockable-companion-panel");
      expect(panel.style.top).toBe("112px");

      // Simulate topbar growing further (e.g., auth strip + wrapped nav row)
      topbarBottom = 136;
      act(() => {
        resizeCallback?.([], {} as ResizeObserver);
      });
      expect(panel.style.top).toBe("144px");

      // Simulate window resize shrinking topbar back to single row
      topbarBottom = 56;
      act(() => {
        window.dispatchEvent(new Event("resize"));
      });
      expect(panel.style.top).toBe("64px");
    } finally {
      globalThis.ResizeObserver = originalRO;
      topbar.remove();
    }
  });
});

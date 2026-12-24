import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";

export enum DockAnchor {
  Right = "right",
  Left = "left",
  Floating = "floating",
}

export interface DockPanelLayout {
  anchor: DockAnchor;
  width: number;
  height: number;
  x: number;
  y: number;
  collapsed: boolean;
}

export const DOCK_PANEL_STORAGE_KEY = "seraph.panel_layout_v1";
const MIN_PANEL_WIDTH = 340;
const MAX_PANEL_WIDTH_ABS = 720;
const MIN_PANEL_HEIGHT = 340;
const EDGE_SNAP_PX = 64;
const DEFAULT_TOP_MARGIN_PX = 68;
const TOPBAR_GAP_PX = 8;
const MOBILE_BREAKPOINT_PX = 860;
const DRAG_THRESHOLD_PX = 4;

export function measureTopMarginPx(): number {
  if (typeof document === "undefined") return DEFAULT_TOP_MARGIN_PX;
  const topbar = document.querySelector(".px-topbar");
  if (!topbar) return DEFAULT_TOP_MARGIN_PX;
  const rect = topbar.getBoundingClientRect();
  if (!Number.isFinite(rect.bottom) || rect.bottom <= 0) {
    return DEFAULT_TOP_MARGIN_PX;
  }
  return Math.ceil(rect.bottom + TOPBAR_GAP_PX);
}

export function defaultDockLayout(
  viewportW = 1280,
  viewportH = 800,
  topMarginPx = DEFAULT_TOP_MARGIN_PX,
): DockPanelLayout {
  const safeTop = Number.isFinite(topMarginPx) && topMarginPx > 0 ? Math.round(topMarginPx) : DEFAULT_TOP_MARGIN_PX;
  const maxW = Math.max(MIN_PANEL_WIDTH, Math.min(MAX_PANEL_WIDTH_ABS, viewportW - 240));
  const width = Math.min(maxW, Math.max(MIN_PANEL_WIDTH, 420));
  const height = Math.max(MIN_PANEL_HEIGHT, Math.min(620, viewportH - safeTop - 24));
  return {
    anchor: DockAnchor.Right,
    width,
    height,
    x: Math.max(12, viewportW - width - 16),
    y: safeTop,
    collapsed: false,
  };
}

export function clampDockLayout(
  raw: DockPanelLayout,
  viewportW: number,
  viewportH: number,
  topMarginPx = DEFAULT_TOP_MARGIN_PX,
): DockPanelLayout {
  const safeVW = Number.isFinite(viewportW) && viewportW > 0 ? viewportW : 1280;
  const safeVH = Number.isFinite(viewportH) && viewportH > 0 ? viewportH : 800;
  const safeTop = Number.isFinite(topMarginPx) && topMarginPx > 0 ? Math.round(topMarginPx) : DEFAULT_TOP_MARGIN_PX;
  const maxW = Math.max(MIN_PANEL_WIDTH, Math.min(MAX_PANEL_WIDTH_ABS, safeVW - 240));
  const width = Math.min(maxW, Math.max(MIN_PANEL_WIDTH, Number.isFinite(raw.width) ? raw.width : 420));
  const maxH = Math.max(MIN_PANEL_HEIGHT, safeVH - safeTop - 16);
  const height = Math.min(maxH, Math.max(MIN_PANEL_HEIGHT, Number.isFinite(raw.height) ? raw.height : maxH));
  const maxX = Math.max(12, safeVW - width - 12);
  const maxY = Math.max(safeTop, safeVH - Math.min(height, 120) - 12);
  const x = Math.min(maxX, Math.max(12, Number.isFinite(raw.x) ? raw.x : maxX));
  const y = Math.min(maxY, Math.max(safeTop, Number.isFinite(raw.y) ? raw.y : safeTop));
  const anchor =
    raw.anchor === DockAnchor.Left || raw.anchor === DockAnchor.Floating || raw.anchor === DockAnchor.Right
      ? raw.anchor
      : DockAnchor.Right;
  return {
    anchor,
    width: Math.round(width),
    height: Math.round(height),
    x: Math.round(x),
    y: Math.round(y),
    collapsed: Boolean(raw.collapsed),
  };
}

export function loadDockLayout(
  viewportW: number,
  viewportH: number,
  topMarginPx = DEFAULT_TOP_MARGIN_PX,
): DockPanelLayout {
  const fallback = defaultDockLayout(viewportW, viewportH, topMarginPx);
  if (typeof window === "undefined") return fallback;
  try {
    const raw = window.localStorage.getItem(DOCK_PANEL_STORAGE_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw) as Partial<DockPanelLayout>;
    if (!parsed || typeof parsed !== "object") return fallback;
    if (
      parsed.anchor !== DockAnchor.Right
      && parsed.anchor !== DockAnchor.Left
      && parsed.anchor !== DockAnchor.Floating
    ) {
      return fallback;
    }
    return clampDockLayout(
      {
        anchor: parsed.anchor,
        width: typeof parsed.width === "number" ? parsed.width : fallback.width,
        height: typeof parsed.height === "number" ? parsed.height : fallback.height,
        x: typeof parsed.x === "number" ? parsed.x : fallback.x,
        y: typeof parsed.y === "number" ? parsed.y : fallback.y,
        collapsed: typeof parsed.collapsed === "boolean" ? parsed.collapsed : false,
      },
      viewportW,
      viewportH,
      topMarginPx,
    );
  } catch {
    return fallback;
  }
}

export function saveDockLayout(layout: DockPanelLayout): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(DOCK_PANEL_STORAGE_KEY, JSON.stringify(layout));
  } catch {
    // Ignore storage write restrictions.
  }
}

export interface DockablePanelProps {
  ariaLabel: string;
  collapsedLabel?: string;
  statusTone?: "ready" | "working" | "alert";
  headerLeading?: ReactNode;
  children: ReactNode;
  className?: string;
}

interface DragOp {
  kind: "move" | "resize-w" | "resize-corner";
  pointerId: number;
  startX: number;
  startY: number;
  originLayout: DockPanelLayout;
  moved: boolean;
}

function getViewportSize(): { w: number; h: number } {
  if (typeof window === "undefined") return { w: 1280, h: 800 };
  return { w: window.innerWidth || 1280, h: window.innerHeight || 800 };
}

export function DockablePanel({
  ariaLabel,
  collapsedLabel = "Seraph · Chat",
  statusTone = "ready",
  headerLeading,
  children,
  className = "",
}: DockablePanelProps) {
  const [viewport, setViewport] = useState<{ w: number; h: number }>(getViewportSize);
  const [topMarginPx, setTopMarginPx] = useState<number>(measureTopMarginPx);
  const topMarginRef = useRef(topMarginPx);
  topMarginRef.current = topMarginPx;
  const [layout, setLayout] = useState<DockPanelLayout>(() => {
    const vp = getViewportSize();
    return loadDockLayout(vp.w, vp.h, measureTopMarginPx());
  });
  const [snapPreview, setSnapPreview] = useState<DockAnchor.Left | DockAnchor.Right | null>(null);
  const layoutRef = useRef(layout);
  layoutRef.current = layout;
  const dragRef = useRef<DragOp | null>(null);
  const isCompactViewport = viewport.w <= MOBILE_BREAKPOINT_PX;

  useEffect(() => {
    if (typeof window === "undefined") return;
    const syncViewportAndTopMargin = () => {
      const nextVp = getViewportSize();
      const nextTop = measureTopMarginPx();
      setViewport((prev) => (prev.w === nextVp.w && prev.h === nextVp.h ? prev : nextVp));
      if (nextTop !== topMarginRef.current) {
        topMarginRef.current = nextTop;
        setTopMarginPx(nextTop);
      }
      if (nextVp.w <= MOBILE_BREAKPOINT_PX && dragRef.current) {
        dragRef.current = null;
        setSnapPreview(null);
      }
      const clamped = clampDockLayout(layoutRef.current, nextVp.w, nextVp.h, nextTop);
      layoutRef.current = clamped;
      setLayout((prev) => (
        prev.anchor === clamped.anchor
        && prev.width === clamped.width
        && prev.height === clamped.height
        && prev.x === clamped.x
        && prev.y === clamped.y
        && prev.collapsed === clamped.collapsed
          ? prev
          : clamped
      ));
    };

    syncViewportAndTopMargin();
    window.addEventListener("resize", syncViewportAndTopMargin);

    let observer: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined" && typeof document !== "undefined") {
      const topbar = document.querySelector(".px-topbar");
      if (topbar) {
        observer = new ResizeObserver(syncViewportAndTopMargin);
        observer.observe(topbar);
      }
    }

    return () => {
      window.removeEventListener("resize", syncViewportAndTopMargin);
      observer?.disconnect();
    };
  }, []);

  const commitLayout = useCallback((next: DockPanelLayout, persist = true) => {
    const vp = getViewportSize();
    const clamped = clampDockLayout(next, vp.w, vp.h, topMarginRef.current);
    layoutRef.current = clamped;
    setLayout(clamped);
    if (persist) {
      saveDockLayout(clamped);
    }
  }, []);

  const handleReset = useCallback(() => {
    const vp = getViewportSize();
    commitLayout(defaultDockLayout(vp.w, vp.h, topMarginRef.current), true);
  }, [commitLayout]);

  const cycleAnchor = useCallback(() => {
    const cur = layoutRef.current;
    const vp = getViewportSize();
    if (cur.anchor === DockAnchor.Right) {
      commitLayout({ ...cur, anchor: DockAnchor.Left }, true);
    } else if (cur.anchor === DockAnchor.Left) {
      commitLayout(
        {
          ...cur,
          anchor: DockAnchor.Floating,
          x: Math.round((vp.w - cur.width) / 2),
          y: topMarginRef.current + 20,
        },
        true,
      );
    } else {
      commitLayout({ ...cur, anchor: DockAnchor.Right }, true);
    }
  }, [commitLayout]);

  const startDrag = (kind: DragOp["kind"]) => (event: ReactPointerEvent<HTMLElement>) => {
    if (isCompactViewport) return;
    if (event.button !== 0 && event.pointerType === "mouse") return;
    if (
      kind === "move"
      && (event.target as HTMLElement | null)?.closest("button, select, input, a, textarea, [role='button']")
    ) {
      return;
    }
    dragRef.current = {
      kind,
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      originLayout: layoutRef.current,
      moved: false,
    };
    event.currentTarget.setPointerCapture?.(event.pointerId);
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLElement>) => {
    const op = dragRef.current;
    if (!op || op.pointerId !== event.pointerId) return;
    const dx = event.clientX - op.startX;
    const dy = event.clientY - op.startY;
    if (!op.moved && Math.hypot(dx, dy) < DRAG_THRESHOLD_PX) return;
    op.moved = true;
    const vp = getViewportSize();

    if (op.kind === "move") {
      if (event.clientX <= EDGE_SNAP_PX) {
        setSnapPreview(DockAnchor.Left);
      } else if (event.clientX >= vp.w - EDGE_SNAP_PX) {
        setSnapPreview(DockAnchor.Right);
      } else {
        setSnapPreview(null);
      }
      const startLeft =
        op.originLayout.anchor === DockAnchor.Left
          ? 16
          : op.originLayout.anchor === DockAnchor.Right
            ? vp.w - op.originLayout.width - 16
            : op.originLayout.x;
      commitLayout(
        {
          ...op.originLayout,
          anchor: DockAnchor.Floating,
          x: startLeft + dx,
          y: op.originLayout.y + dy,
        },
        false,
      );
      return;
    }

    if (op.kind === "resize-w") {
      const sign = op.originLayout.anchor === DockAnchor.Left ? 1 : -1;
      commitLayout(
        {
          ...op.originLayout,
          width: op.originLayout.width + sign * dx,
        },
        false,
      );
      return;
    }

    commitLayout(
      {
        ...op.originLayout,
        width: op.originLayout.width + dx,
        height: op.originLayout.height + dy,
      },
      false,
    );
  };

  const releaseCaptureSafely = (el: HTMLElement, pointerId: number) => {
    try {
      if (el.hasPointerCapture?.(pointerId)) {
        el.releasePointerCapture?.(pointerId);
      }
    } catch {
      // Capture may already have been released by the browser.
    }
  };

  const handlePointerUp = (event: ReactPointerEvent<HTMLElement>) => {
    const op = dragRef.current;
    if (!op || op.pointerId !== event.pointerId) return;
    dragRef.current = null;
    releaseCaptureSafely(event.currentTarget, event.pointerId);

    if (op.moved && op.kind === "move") {
      const vp = getViewportSize();
      if (event.clientX <= EDGE_SNAP_PX) {
        commitLayout({ ...layoutRef.current, anchor: DockAnchor.Left }, true);
      } else if (event.clientX >= vp.w - EDGE_SNAP_PX) {
        commitLayout({ ...layoutRef.current, anchor: DockAnchor.Right }, true);
      } else {
        saveDockLayout(layoutRef.current);
      }
    } else if (op.moved) {
      saveDockLayout(layoutRef.current);
    }
    setSnapPreview(null);
  };

  const handlePointerCancel = (event: ReactPointerEvent<HTMLElement>) => {
    const op = dragRef.current;
    if (!op || op.pointerId !== event.pointerId) return;
    dragRef.current = null;
    releaseCaptureSafely(event.currentTarget, event.pointerId);
    setSnapPreview(null);
    commitLayout(op.originLayout, false);
  };

  // Compact Pocket GBA fallback (<= 860px): keep headerLeading (title + status badge) visible.
  if (isCompactViewport) {
    return (
      <section className={`px-companion-dock ${className}`.trim()} aria-label={ariaLabel}>
        {headerLeading ? (
          <div className="px-dock-compact-header">{headerLeading}</div>
        ) : null}
        {children}
      </section>
    );
  }

  if (layout.collapsed) {
    return (
      <button
        type="button"
        className={`px-dock-pill px-dock-pill--${layout.anchor === DockAnchor.Left ? "left" : "right"}`}
        data-testid="dock-collapsed-pill"
        aria-label={`Expand ${ariaLabel}`}
        onClick={() => commitLayout({ ...layoutRef.current, collapsed: false }, true)}
      >
        <span className={`px-dock-pill-dot px-dock-pill-dot--${statusTone}`} aria-hidden="true" />
        <span>{collapsedLabel}</span>
      </button>
    );
  }

  const panelStyle: CSSProperties =
    layout.anchor === DockAnchor.Floating
      ? {
          position: "fixed",
          left: `${layout.x}px`,
          top: `${Math.max(topMarginPx, layout.y)}px`,
          width: `${layout.width}px`,
          height: `${layout.height}px`,
          maxHeight: "none",
          zIndex: 14,
        }
      : {
          position: "fixed",
          top: `${topMarginPx}px`,
          bottom: "12px",
          [layout.anchor === DockAnchor.Left ? "left" : "right"]: "12px",
          width: `${layout.width}px`,
          height: "auto",
          maxHeight: "none",
          zIndex: 14,
        };

  return (
    <>
      {snapPreview ? (
        <div
          className={`px-dock-snap-preview px-dock-snap-preview--${snapPreview}`}
          aria-hidden="true"
        />
      ) : null}
      <section
        className={`px-companion-dock px-dock-panel px-dock-panel--${layout.anchor} ${className}`.trim()}
        aria-label={ariaLabel}
        data-testid="dockable-companion-panel"
        data-dock-anchor={layout.anchor}
        style={panelStyle}
      >
        <div
          className="px-dock-drag-bar"
          data-testid="dock-drag-handle"
          title="Drag to move panel · Drag to screen edge to snap · Double-click to reset"
          onPointerDown={startDrag("move")}
          onPointerMove={handlePointerMove}
          onPointerUp={handlePointerUp}
          onPointerCancel={handlePointerCancel}
          onLostPointerCapture={handlePointerCancel}
          onDoubleClick={handleReset}
        >
          <span className="px-dock-grip" aria-hidden="true">⋮⋮</span>
          <div className="px-dock-drag-leading">{headerLeading}</div>
          <div className="px-dock-actions">
            <button
              type="button"
              className="px-dock-action-btn"
              data-testid="dock-anchor-cycle"
              aria-label={`Panel position: ${layout.anchor}. Click to move`}
              title="Move panel (Right / Left / Float)"
              onClick={cycleAnchor}
            >
              {layout.anchor === DockAnchor.Right
                ? "◫"
                : layout.anchor === DockAnchor.Left
                  ? "◧"
                  : "⧉"}
            </button>
            <button
              type="button"
              className="px-dock-action-btn"
              data-testid="dock-collapse-btn"
              aria-label="Collapse chat panel"
              title="Collapse chat to pill"
              onClick={() => commitLayout({ ...layoutRef.current, collapsed: true }, true)}
            >
              −
            </button>
          </div>
        </div>

        <div className="px-dock-content">{children}</div>

        {layout.anchor === DockAnchor.Floating ? (
          <div
            className="px-dock-resize-corner"
            data-testid="dock-resize-corner"
            aria-hidden="true"
            onPointerDown={startDrag("resize-corner")}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            onPointerCancel={handlePointerCancel}
            onLostPointerCapture={handlePointerCancel}
          />
        ) : (
          <div
            className={`px-dock-resize-edge px-dock-resize-edge--${layout.anchor}`}
            data-testid="dock-resize-edge"
            aria-hidden="true"
            onPointerDown={startDrag("resize-w")}
            onPointerMove={handlePointerMove}
            onPointerUp={handlePointerUp}
            onPointerCancel={handlePointerCancel}
            onLostPointerCapture={handlePointerCancel}
          />
        )}
      </section>
    </>
  );
}

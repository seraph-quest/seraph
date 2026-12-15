import { createContext, useContext, type ReactNode } from "react";
import { PANEL_MIN_SIZES } from "../../stores/panelLayoutStore";
import { useDragResize } from "../../hooks/useDragResize";
import { ResizeHandles } from "../ResizeHandles";
import type { CockpitPaneId } from "./layouts";

/**
 * Section mode (#1172) lays existing panes out in the canvas flow. Docked
 * windows render without the floating geometry and drag/resize handles so
 * section scrolling can never rewrite the saved Workspace windows layout.
 */
export const WorkspaceDockedContext = createContext(false);

export function CockpitWorkspaceWindow({
  panelId,
  title,
  meta,
  hint,
  showHint,
  minWidth,
  minHeight,
  onClose,
  children,
}: {
  panelId: CockpitPaneId;
  title: string;
  meta: string;
  hint?: string | null;
  showHint?: boolean;
  minWidth?: number;
  minHeight?: number;
  onClose?: () => void;
  children: ReactNode | ((state: { isFront: boolean }) => ReactNode);
}) {
  const resolvedMinWidth = PANEL_MIN_SIZES[panelId]?.width ?? minWidth ?? 240;
  const resolvedMinHeight = PANEL_MIN_SIZES[panelId]?.height ?? minHeight ?? 160;
  const { panelRef, dragHandleProps, resizeHandleProps, style, isFront, bringToFront } = useDragResize(panelId, {
    minWidth: resolvedMinWidth,
    minHeight: resolvedMinHeight,
  });
  const docked = useContext(WorkspaceDockedContext);

  return (
    <section
      ref={docked ? undefined : panelRef}
      className={`cockpit-window ${isFront && !docked ? "cockpit-window--active" : ""}`}
      style={docked ? undefined : style}
      onPointerDown={docked ? undefined : bringToFront}
    >
      {docked ? null : <ResizeHandles resizeHandleProps={resizeHandleProps} />}
      <div className="cockpit-window-header" {...(docked ? {} : dragHandleProps)}>
        <div className="cockpit-window-header-main">
          <div className="cockpit-window-title">{title}</div>
          <div className="cockpit-window-meta">{meta}</div>
        </div>
        <div className="cockpit-window-controls">
          {onClose ? (
            <button
              type="button"
              className="cockpit-window-control cockpit-window-control--close"
              title={`Hide ${title}`}
              aria-label={`Hide ${title}`}
              onPointerDown={(event) => event.stopPropagation()}
              onClick={(event) => {
                event.stopPropagation();
                onClose();
              }}
            >
              x
            </button>
          ) : null}
        </div>
      </div>
      {showHint && hint ? <div className="cockpit-window-hint">{hint}</div> : null}
      <div className="cockpit-window-body">
        {typeof children === "function" ? children({ isFront }) : children}
      </div>
    </section>
  );
}

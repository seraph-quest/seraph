// Workspace windows drawer of the cockpit (#1516): split out of CockpitView so it
// re-renders only when its own props change. Behaviour and DOM are unchanged.
import {
  CORE_PANE_IDS,
  COCKPIT_LAYOUTS,
  COCKPIT_PANES,
  type CockpitLayoutId,
  type CockpitPaneDefinition,
  type CockpitPaneId,
} from "./layouts";

// Static pane grouping for the drawer. Moved verbatim from the CockpitView
// useMemo with an empty dependency list; module scope keeps one stable identity.
const PANES_BY_GROUP: Array<[string, CockpitPaneDefinition[]]> = (() => {
  const grouped = new Map<string, CockpitPaneDefinition[]>();
  for (const pane of COCKPIT_PANES) {
    const current = grouped.get(pane.group) ?? [];
    current.push(pane);
    grouped.set(pane.group, current);
  }
  return Array.from(grouped.entries());
})();

export interface WindowsMenuDrawerProps {
  onClose: () => void;
  visiblePaneCount: number;
  activeLayoutId: CockpitLayoutId;
  onSelectLayout: (layoutId: CockpitLayoutId) => void;
  onResetWorkspace: () => void;
  onSaveWorkspace: () => void;
  onShowAll: () => void;
  onHideNonCore: () => void;
  paneVisibility: Record<CockpitPaneId, boolean>;
  onTogglePane: (paneId: CockpitPaneId) => void;
  onFocusPane: (paneId: CockpitPaneId) => void;
}

export function WindowsMenuDrawer({
  onClose,
  visiblePaneCount,
  activeLayoutId,
  onSelectLayout,
  onResetWorkspace,
  onSaveWorkspace,
  onShowAll,
  onHideNonCore,
  paneVisibility,
  onTogglePane,
  onFocusPane,
}: WindowsMenuDrawerProps) {
  return (
                  <div role="dialog" aria-label="Workspace windows" className="cockpit-windows-menu cockpit-windows-menu--brand cockpit-window-launcher-drawer retro-scrollbar">
                    <div className="cockpit-window-launcher-header">
                      <div className="cockpit-window-launcher-title">Workspace windows</div>
                      <div className="cockpit-window-launcher-meta">{visiblePaneCount}/{COCKPIT_PANES.length} visible</div>
                      <button
                        type="button"
                        className="cockpit-windows-menu-action"
                        aria-label="Close windows menu"
                        onClick={onClose}
                      >
                        Close
                      </button>
                    </div>
                    <div className="cockpit-windows-menu-group" role="group" aria-label="Layout">
                      <div className="cockpit-windows-menu-group-title">Layout</div>
                <div className="cockpit-layout-row">
                  {Object.values(COCKPIT_LAYOUTS).map((layout) => (
                    <button
                      key={layout.id}
                      className={`cockpit-action cockpit-action--ghost ${
                        activeLayoutId === layout.id ? "cockpit-action--active" : ""
                      }`}
                      onClick={() => onSelectLayout(layout.id)}
                      title={layout.description}
                    >
                      {layout.label}
                    </button>
                  ))}
                  <button className="cockpit-action cockpit-action--ghost" onClick={onResetWorkspace}>
                    Reset view
                  </button>
                  <button className="cockpit-action cockpit-action--ghost" onClick={onSaveWorkspace}>
                    Save view
                  </button>
                </div>
                    </div>
                    <div className="cockpit-windows-menu-toolbar">
                      <button
                        className="cockpit-windows-menu-action"
                        onClick={onShowAll}
                      >
                        Show all
                      </button>
                      <button className="cockpit-windows-menu-action" onClick={onHideNonCore}>
                        Hide non-core
                      </button>
                      <button className="cockpit-windows-menu-action" onClick={onResetWorkspace}>
                        Reset workspace
                      </button>
                    </div>
                    {PANES_BY_GROUP.map(([group, panes]) => (
                      <div key={group} className="cockpit-windows-menu-group">
                        <div className="cockpit-windows-menu-group-title">{group}</div>
                        {panes.map((pane) => {
                          const isCorePane = CORE_PANE_IDS.includes(pane.id);
                          return (
                            <div key={pane.id} className="cockpit-windows-menu-row">
                              <button
                                className={`cockpit-windows-menu-toggle ${paneVisibility[pane.id] ? "active" : ""}`}
                                onClick={() => onTogglePane(pane.id)}
                              >
                                <span className="cockpit-windows-menu-check">{paneVisibility[pane.id] ? "■" : "□"}</span>
                                <span>{pane.label}</span>
                                {isCorePane ? <span className="cockpit-windows-menu-core">core</span> : null}
                              </button>
                              <button
                                className="cockpit-windows-menu-focus"
                                onClick={() => onFocusPane(pane.id)}
                              >
                                Focus
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    ))}
                  </div>
  );
}

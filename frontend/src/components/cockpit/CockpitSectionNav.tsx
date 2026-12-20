import { useEffect, useRef, useState, type ReactNode } from "react";

import type { CockpitSection } from "../../stores/cockpitLayoutStore";

export const COCKPIT_SECTIONS: Array<{ id: CockpitSection; label: string }> = [
  { id: "home", label: "Home" },
  { id: "inbox", label: "Inbox" },
  { id: "work", label: "Work" },
  { id: "goals", label: "Goals" },
  { id: "library", label: "Library" },
  { id: "connections", label: "Connections" },
  { id: "reports", label: "Reports" },
  { id: "coach", label: "Coach" },
];

export type PrimaryCompanionView =
  | {
      id: "today" | "journal" | "reports";
      label: string;
      section: CockpitSection;
      testId: string;
      icon: string;
    }
  | {
      id: "settings";
      label: string;
      action: "settings";
      testId: string;
      icon: string;
    };

export const PRIMARY_COMPANION_VIEWS: PrimaryCompanionView[] = [
  {
    id: "today",
    label: "Today",
    section: "home" as CockpitSection,
    testId: "cockpit-section-home",
    icon: "/pixel/icon-today.png",
  },
  {
    id: "journal",
    label: "Journal",
    section: "library" as CockpitSection,
    testId: "cockpit-section-journal",
    icon: "/pixel/icon-journal.png",
  },
  {
    id: "reports",
    label: "Reports",
    section: "reports" as CockpitSection,
    testId: "cockpit-section-reports",
    icon: "/pixel/icon-reports.png",
  },
  {
    id: "settings",
    label: "Settings",
    action: "settings" as const,
    testId: "cockpit-section-settings",
    icon: "/pixel/icon-settings.png",
  },
];

export const OPERATOR_CONSOLE_SECTIONS: Array<{ id: CockpitSection; label: string }> = [
  { id: "inbox", label: "Inbox" },
  { id: "work", label: "Work" },
  { id: "goals", label: "Goals" },
  { id: "library", label: "Library" },
  { id: "connections", label: "Connections" },
];

export interface CockpitSectionNavProps {
  activeSection: CockpitSection;
  onSelect: (section: CockpitSection) => void;
  /** "Needs you" summary rendered above the sections (#1172). */
  attention?: ReactNode;
  coachAvailable?: boolean;
  settingsOpen?: boolean;
  onOpenSettings?: () => void;
  operatorConsoleOpen?: boolean;
  onToggleOperatorConsole?: () => void;
  onOpenWorkspaceWindows?: () => void;
}

export function isAutoExpandOperatorSection(section: CockpitSection, coachAvailable: boolean): boolean {
  if (!OPERATOR_CONSOLE_SECTIONS.some((entry) => entry.id === section)) {
    return false;
  }
  return section !== "library" || coachAvailable;
}

export function CockpitSectionNav({
  activeSection,
  onSelect,
  attention,
  coachAvailable = false,
  settingsOpen = false,
  onOpenSettings,
  operatorConsoleOpen,
  onToggleOperatorConsole,
  onOpenWorkspaceWindows,
}: CockpitSectionNavProps) {
  const [localOperatorConsoleOpen, setLocalOperatorConsoleOpen] = useState(() =>
    isAutoExpandOperatorSection(activeSection, coachAvailable),
  );
  const prevActiveSectionRef = useRef(activeSection);

  useEffect(() => {
    if (prevActiveSectionRef.current !== activeSection) {
      prevActiveSectionRef.current = activeSection;
      if (operatorConsoleOpen === undefined && isAutoExpandOperatorSection(activeSection, coachAvailable)) {
        setLocalOperatorConsoleOpen(true);
      }
    }
  }, [activeSection, coachAvailable, operatorConsoleOpen]);

  const isOperatorConsoleExpanded = operatorConsoleOpen !== undefined
    ? operatorConsoleOpen
    : localOperatorConsoleOpen;

  const handleToggleOperatorConsole = () => {
    if (onToggleOperatorConsole) {
      onToggleOperatorConsole();
    }
    if (operatorConsoleOpen === undefined) {
      setLocalOperatorConsoleOpen((current) => !current);
    }
  };

  return (
    <nav className="cockpit-section-nav" aria-label="Workspace sections" data-testid="cockpit-section-nav">
      {attention ? <div className="cockpit-section-nav-attention">{attention}</div> : null}

      <div className="cockpit-section-nav-primary" data-testid="cockpit-primary-nav">
        {PRIMARY_COMPANION_VIEWS.map((view) => {
          if ("action" in view) {
            const isPressed = Boolean(settingsOpen);
            return (
              <button
                key={view.id}
                type="button"
                className={`cockpit-section-nav-button ${isPressed ? "active" : ""}`}
                data-testid={view.testId}
                aria-pressed={isPressed}
                onClick={() => onOpenSettings?.()}
              >
                <img
                  src={view.icon}
                  alt=""
                  aria-hidden="true"
                  className="cockpit-nav-pixel-icon rpg-pixel-sprite"
                  width={24}
                  height={24}
                />
                <span className="cockpit-section-nav-label">{view.label}</span>
              </button>
            );
          }

          const targetSection: CockpitSection = view.id === "journal"
            ? (coachAvailable ? "coach" : "library")
            : view.section;
          const isCurrent = view.id === "journal"
            ? activeSection === "coach" || (activeSection === "library" && (!coachAvailable || !isOperatorConsoleExpanded))
            : activeSection === view.section;

          return (
            <button
              key={view.id}
              type="button"
              className={`cockpit-section-nav-button ${isCurrent ? "active" : ""}`}
              data-testid={view.testId}
              aria-current={isCurrent ? "page" : undefined}
              onClick={() => {
                if (view.id === "journal" && !coachAvailable && isOperatorConsoleExpanded) {
                  if (onToggleOperatorConsole) onToggleOperatorConsole();
                  if (operatorConsoleOpen === undefined) setLocalOperatorConsoleOpen(false);
                }
                onSelect(targetSection);
              }}
            >
              <img
                src={view.icon}
                alt=""
                aria-hidden="true"
                className="cockpit-nav-pixel-icon rpg-pixel-sprite"
                width={24}
                height={24}
              />
              <span className="cockpit-section-nav-label">{view.label}</span>
            </button>
          );
        })}
      </div>

      <div className="cockpit-operator-console-group">
        <button
          type="button"
          className={`cockpit-operator-console-toggle ${isOperatorConsoleExpanded ? "active" : ""}`}
          data-testid="cockpit-operator-console-toggle"
          aria-expanded={isOperatorConsoleExpanded}
          onClick={handleToggleOperatorConsole}
        >
          Operator Console
        </button>

        {isOperatorConsoleExpanded ? (
          <div
            className="cockpit-operator-console-drawer"
            data-testid="cockpit-operator-console-drawer"
            role="region"
            aria-label="Operator Console"
          >
            {OPERATOR_CONSOLE_SECTIONS.map((section) => (
              <button
                key={section.id}
                type="button"
                className={`cockpit-section-nav-button cockpit-section-nav-button--console ${activeSection === section.id ? "active" : ""}`}
                data-testid={`cockpit-section-${section.id}`}
                aria-current={activeSection === section.id ? "page" : undefined}
                onClick={() => onSelect(section.id)}
              >
                {section.label}
              </button>
            ))}
            {onOpenWorkspaceWindows ? (
              <button
                type="button"
                className="cockpit-section-nav-button cockpit-section-nav-button--console"
                data-testid="cockpit-open-workspace-windows"
                onClick={onOpenWorkspaceWindows}
              >
                Workspace windows
              </button>
            ) : null}
          </div>
        ) : null}
      </div>
    </nav>
  );
}

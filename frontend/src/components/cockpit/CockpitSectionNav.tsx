import { useState, type ReactNode } from "react";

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

export interface CockpitSectionNavProps {
  activeSection: CockpitSection;
  onSelect: (section: CockpitSection) => void;
  /** "Needs you" summary rendered above the sections (#1172). */
  attention?: ReactNode;
  coachAvailable?: boolean;
}

export function CockpitSectionNav({ activeSection, onSelect, attention, coachAvailable = false }: CockpitSectionNavProps) {
  const [moreOpen, setMoreOpen] = useState(false);
  const sections = COCKPIT_SECTIONS.filter(({ id }) => id !== "coach" || coachAvailable);
  const primary = sections.slice(0, 4);
  const secondary = sections.slice(4);

  const select = (section: CockpitSection) => {
    onSelect(section);
    setMoreOpen(false);
  };

  return (
    <nav className="cockpit-section-nav" aria-label="Workspace sections" data-testid="cockpit-section-nav">
      {attention ? <div className="cockpit-section-nav-attention">{attention}</div> : null}
      <div className="cockpit-section-nav-desktop">
        {sections.map((section) => (
          <button
            key={section.id}
            type="button"
            className={`cockpit-section-nav-button ${activeSection === section.id ? "active" : ""}`}
            data-testid={`cockpit-section-${section.id}`}
            aria-current={activeSection === section.id ? "page" : undefined}
            onClick={() => select(section.id)}
          >
            {section.label}
          </button>
        ))}
      </div>
      <div className="cockpit-section-nav-mobile">
        {primary.map((section) => (
          <button
            key={section.id}
            type="button"
            className={`cockpit-section-nav-button ${activeSection === section.id ? "active" : ""}`}
            data-testid={`cockpit-section-mobile-${section.id}`}
            aria-current={activeSection === section.id ? "page" : undefined}
            onClick={() => select(section.id)}
          >
            {section.label}
          </button>
        ))}
        <div className="cockpit-section-nav-more">
          <button
            type="button"
            className={`cockpit-section-nav-button ${secondary.some((section) => activeSection === section.id) ? "active" : ""}`}
            aria-expanded={moreOpen}
            aria-haspopup="menu"
            onClick={() => setMoreOpen((current) => !current)}
          >
            More
          </button>
          {moreOpen ? (
            <div className="cockpit-section-nav-more-menu" role="menu" aria-label="More workspace sections">
              {secondary.map((section) => (
                <button
                  key={section.id}
                  type="button"
                  role="menuitem"
                  data-testid={`cockpit-section-mobile-${section.id}`}
                  aria-current={activeSection === section.id ? "page" : undefined}
                  onClick={() => select(section.id)}
                >
                  {section.label}
                </button>
              ))}
            </div>
          ) : null}
        </div>
      </div>
    </nav>
  );
}

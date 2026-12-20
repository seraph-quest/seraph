import type { ReactNode } from "react";

export interface PixelTabItem<T extends string> {
  id: T;
  label: string;
  icon?: ReactNode;
  badgeCount?: number;
}

export interface PixelTabsProps<T extends string> {
  tabs: ReadonlyArray<PixelTabItem<T>>;
  active: T;
  onSelect: (id: T) => void;
  ariaLabel?: string;
}

export function PixelTabs<T extends string>({
  tabs,
  active,
  onSelect,
  ariaLabel = "RPG Console Navigation",
}: PixelTabsProps<T>) {
  return (
    <nav className="px-tabs" role="tablist" aria-label={ariaLabel}>
      {tabs.map((tab) => {
        const selected = tab.id === active;
        return (
          <button
            key={tab.id}
            type="button"
            role="tab"
            aria-selected={selected}
            className="px-tab"
            onClick={() => onSelect(tab.id)}
          >
            {tab.icon}
            <span>{tab.label}</span>
            {typeof tab.badgeCount === "number" && tab.badgeCount > 0 ? (
              <span className="px-badge px-badge--needs_you">{tab.badgeCount}</span>
            ) : null}
          </button>
        );
      })}
    </nav>
  );
}

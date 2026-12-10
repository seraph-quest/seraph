import { describe, expect, it } from "vitest";

import { CONNECTION_SOURCES, DESKTOP_SECTION } from "./connectionsOverview";
import { resolveSettingsSection } from "./settingsNavigation";
import settingsPanel from "../components/SettingsPanel.tsx?raw";

// The Connections list and Settings → Accounts must not drift (#1368 slice 7):
// every Accounts card has a row source, and every row opens an Accounts card.
// It reads SettingsPanel.tsx's source (Vite's ?raw import), because the Accounts groups are JSX.

/** Accounts anchors that deliberately have no row source of their own. Keep each one commented. */
const EXCLUDED_ACCOUNT_ANCHORS: Readonly<Record<string, string>> = {
  // None today. The desktop card ("native") is covered by the desktop row,
  // which reads the continuity read Connections already makes.
};

function accountsAnchors(): string[] {
  const start = settingsPanel.indexOf('{activeSection === "accounts" && (');
  expect(start).toBeGreaterThan(-1);
  const end = settingsPanel.indexOf("{activeSection ===", start + 1);
  const block = settingsPanel.slice(start, end === -1 ? undefined : end);
  return [...block.matchAll(/<SettingsGroup anchor="([^"]+)"/g)].map((match) => match[1]);
}

describe("Connections rows and Settings → Accounts", () => {
  const rowSections = [...CONNECTION_SOURCES.map((source) => source.section), DESKTOP_SECTION];

  it("finds the Accounts groups", () => {
    expect(accountsAnchors().length).toBeGreaterThan(5);
  });

  it("has a row source for every Accounts card, or a commented exclusion", () => {
    const missing = accountsAnchors().filter((anchor) => !rowSections.includes(anchor as never) && !(anchor in EXCLUDED_ACCOUNT_ANCHORS));
    expect(missing).toEqual([]);
  });

  it("opens only Accounts cards that exist", () => {
    const anchors = accountsAnchors();
    rowSections.forEach((section) => {
      const target = resolveSettingsSection(section);
      expect({ section, tab: target.tab, anchor: target.anchor }).toEqual({ section, tab: "accounts", anchor: section });
      expect(anchors).toContain(section);
    });
  });
});

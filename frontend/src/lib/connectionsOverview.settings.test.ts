import { describe, expect, it } from "vitest";

import { CONNECTION_SOURCES, DESKTOP_SECTION } from "./connectionsOverview";
import { resolveSettingsSection, type SettingsSectionId } from "./settingsNavigation";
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
  // Every group must name its anchor as a literal, in any attribute order; anything else fails loudly here.
  const groups = [...block.matchAll(/<SettingsGroup\b[^>]*>/g)].map((match) => match[0]);
  const anchors = groups.map((tag) => /\banchor="([^"]+)"/.exec(tag)?.[1]);
  expect(groups.filter((_, index) => anchors[index] === undefined), "SettingsGroup without a literal anchor in Accounts").toEqual([]);
  return anchors.filter((anchor): anchor is string => anchor !== undefined);
}

describe("Connections rows and Settings → Accounts", () => {
  const rowSections: SettingsSectionId[] = [...CONNECTION_SOURCES.map((source) => source.section), DESKTOP_SECTION];
  const rowAnchors: readonly string[] = rowSections;

  it("finds the Accounts groups", () => {
    expect(accountsAnchors().length).toBeGreaterThan(5);
  });

  it("has a row source for every Accounts card, or a commented exclusion", () => {
    const missing = accountsAnchors().filter((anchor) => !rowAnchors.includes(anchor) && !(anchor in EXCLUDED_ACCOUNT_ANCHORS));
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

import { appEventBus } from "./appEventBus";

/**
 * The six Settings tabs (#1280 PR 2), in tab-bar order. The service tab is
 * "Accounts" because the cockpit already has a "Connections" page.
 */
export type SettingsTabId = "model" | "general" | "accounts" | "automation" | "extensions" | "diagnostics";

export const SETTINGS_TABS: ReadonlyArray<{ id: SettingsTabId; label: string }> = [
  { id: "model", label: "Model" },
  { id: "general", label: "General" },
  { id: "accounts", label: "Accounts" },
  { id: "automation", label: "Automation" },
  { id: "extensions", label: "Extensions" },
  { id: "diagnostics", label: "Diagnostics" },
];

/**
 * Sections that other surfaces may deep-link into (#1172). Every id from the
 * old 17-tab layout stays valid and resolves to the tab that now holds it.
 */
export type SettingsSectionId =
  | SettingsTabId
  /** The old first tab; the Model tab now. */
  | "artifacts"
  | "native"
  | "telegram"
  | "repo-sandbox"
  /** #1130 slice 3: local services agent commands may reach. */
  | "agent-network"
  | "policies"
  | "audit"
  | "workflows"
  | "guardian"
  | "calendar"
  | "mail"
  | "github"
  | "moltbook"
  /** #1309: SDK connectors (one generic card each). */
  | "connectors"
  | "forgejo"
  | "skills"
  | "discover"
  | "mcp"
  /** Background inference jobs, which moved from the Model fold to Automation. */
  | "background-jobs"
  /** #1280 PR 3: pieces of the old first tab's "Advanced and diagnostics" fold. */
  | "screenshot-folder"
  | "reports"
  | "runtime-host"
  | "model-routes"
  | "near-slots"
  | "openrouter"
  | "near-text"
  | "cost-ledger"
  | "capability-checks";

/** Where a section id lands: its tab, and the in-tab anchor to scroll to. */
export interface SettingsSectionTarget {
  tab: SettingsTabId;
  anchor?: string;
}

export const SETTINGS_SECTION_TARGETS: Readonly<Record<SettingsSectionId, SettingsSectionTarget>> = {
  model: { tab: "model" },
  artifacts: { tab: "model" },
  general: { tab: "general", anchor: "general" },
  policies: { tab: "general", anchor: "policies" },
  accounts: { tab: "accounts" },
  telegram: { tab: "accounts", anchor: "telegram" },
  calendar: { tab: "accounts", anchor: "calendar" },
  mail: { tab: "accounts", anchor: "mail" },
  github: { tab: "accounts", anchor: "github" },
  forgejo: { tab: "accounts", anchor: "forgejo" },
  moltbook: { tab: "accounts", anchor: "moltbook" },
  connectors: { tab: "accounts", anchor: "connectors" },
  native: { tab: "accounts", anchor: "native" },
  automation: { tab: "automation" },
  workflows: { tab: "automation", anchor: "workflows" },
  guardian: { tab: "automation", anchor: "guardian" },
  "repo-sandbox": { tab: "automation", anchor: "repo-sandbox" },
  "agent-network": { tab: "automation", anchor: "agent-network" },
  "background-jobs": { tab: "automation", anchor: "background-jobs" },
  "screenshot-folder": { tab: "automation", anchor: "screenshot-folder" },
  reports: { tab: "automation", anchor: "reports" },
  extensions: { tab: "extensions" },
  skills: { tab: "extensions", anchor: "skills" },
  discover: { tab: "extensions", anchor: "discover" },
  mcp: { tab: "extensions", anchor: "mcp" },
  diagnostics: { tab: "diagnostics" },
  audit: { tab: "diagnostics", anchor: "audit" },
  // Diagnostics folds; a deep link opens the fold it names.
  "runtime-host": { tab: "diagnostics", anchor: "runtime-host" },
  "model-routes": { tab: "diagnostics", anchor: "model-routes" },
  "near-slots": { tab: "diagnostics", anchor: "near-slots" },
  openrouter: { tab: "diagnostics", anchor: "openrouter" },
  "near-text": { tab: "diagnostics", anchor: "near-text" },
  "cost-ledger": { tab: "diagnostics", anchor: "cost-ledger" },
  "capability-checks": { tab: "diagnostics", anchor: "capability-checks" },
};

/** Resolve any current or legacy section id to its tab and anchor. */
export function resolveSettingsSection(section: SettingsSectionId): SettingsSectionTarget {
  return SETTINGS_SECTION_TARGETS[section];
}

/** DOM id of an in-tab anchor; the panel renders it and deep links scroll to it. */
export function settingsAnchorId(anchor: string): string {
  return `settings-section-${anchor}`;
}

/** Accept a server-sent section id only when the panel knows it. */
export function settingsSectionFrom(value: unknown): SettingsSectionId | undefined {
  return typeof value === "string" && Object.prototype.hasOwnProperty.call(SETTINGS_SECTION_TARGETS, value)
    ? value as SettingsSectionId
    : undefined;
}

/** Something inside a section to bring into view after it opens. */
export type SettingsFocusTarget = "model-card";

export interface SettingsOpenSectionEvent {
  section: SettingsSectionId;
  focus?: SettingsFocusTarget;
}

export const SETTINGS_OPEN_SECTION_EVENT = "settings:open-section";
/** DOM id of the Model card, the target of the "model-card" focus hint. */
export const SETTINGS_MODEL_CARD_ID = "settings-model-card";

/** Open the Settings panel on one section. The panel owns the open state. */
export function openSettingsSection(section: SettingsSectionId, focus?: SettingsFocusTarget): void {
  // "model" always brings the Model card into view.
  const target = focus ?? (section === "model" ? "model-card" : undefined);
  appEventBus.emit<SettingsOpenSectionEvent>(SETTINGS_OPEN_SECTION_EVENT, target ? { section, focus: target } : { section });
}

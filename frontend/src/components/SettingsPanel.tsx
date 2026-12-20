import { useState, useEffect, useLayoutEffect, useRef } from "react";
import type React from "react";
import { Button, Fold } from "./ui";
import { useChatStore } from "../stores/chatStore";
import { InterruptionModeToggle } from "./settings/InterruptionModeToggle";
import { DaemonStatus } from "./settings/DaemonStatus";
import { ToolPolicyModeToggle } from "./settings/ToolPolicyModeToggle";
import { McpPolicyModeToggle } from "./settings/McpPolicyModeToggle";
import { ApprovalModeToggle } from "./settings/ApprovalModeToggle";
import { WorkflowPanel } from "./settings/WorkflowPanel";
import { SourceWatchPanel } from "./settings/SourceWatchPanel";
import { ModelTab } from "./settings/ModelTab";
import { DiagnosticsTab } from "./settings/DiagnosticsTab";
import { ScreenshotFolderPanel } from "./settings/ScreenshotFolderPanel";
import { ReportDeliveryPanel } from "./settings/ReportDeliveryPanel";
import { ArtifactStorageScope } from "./settings/settingsData";
import { AgentNetworkAllowListPanel } from "./settings/AgentNetworkAllowListPanel";
import { BackgroundInferencePanel } from "./settings/BackgroundInferencePanel";
import { TelegramPairingPanel } from "./settings/TelegramPairingPanel";
import { CalendarConnectionPanel } from "./settings/CalendarConnectionPanel";
import { SettingsAnchorTargetContext, SettingsDetails, SettingsGroup } from "./settings/settingsLayout";
import { ExtensionsTab } from "./settings/ExtensionsCards";
import { CalendarRescheduleProfiles } from "./settings/CalendarRescheduleProfiles";
import { SelectedContextPairing } from "./settings/SelectedContextPairing";
import { MemorySettingsPanel } from "./settings/MemorySettingsPanel";
import { CoachPhonePairing } from "./settings/CoachPhonePairing";
import { DesktopDaemonPairing } from "./settings/DesktopDaemonPairing";
import { GitHubConnectionPanel } from "./settings/GitHubConnectionPanel";
import { GitHubActivityPanel } from "./settings/GitHubActivityPanel";
import { ConnectorAccounts } from "./settings/ConnectorAccounts";
import { CoachEvidencePanel } from "./settings/CoachEvidencePanel";
import { MoltbookConnectionPanel } from "./settings/MoltbookConnectionPanel";
import { ForgejoTitlePanel } from "./settings/ForgejoTitlePanel";
import { RepoSandboxPanel } from "./settings/RepoSandboxPanel";
import { MailConnectionPanel } from "./settings/MailConnectionPanel";
import { useOptionalOperatorAuth } from "./auth/OperatorAuthGate";
import { isLocalNoLoginSession, LocalNoLoginBadge } from "./auth/localNoLogin";
import {
  openSettingsSection,
  resolveSettingsSection,
  settingsAnchorId,
  settingsSectionFrom,
  SETTINGS_MODEL_CARD_ID,
  SETTINGS_OPEN_SECTION_EVENT,
  SETTINGS_TABS,
  type SettingsOpenSectionEvent,
  type SettingsTabId,
} from "../lib/settingsNavigation";
import { appEventBus } from "../lib/appEventBus";
import { SERAPH_RELEASE_VERSION } from "../config/release";

type OperatorAuth = NonNullable<ReturnType<typeof useOptionalOperatorAuth>>;

const ADVANCED_MODE_STORAGE_KEY = "seraph.settings.advanced";
const SIMPLE_SETTINGS_TABS: ReadonlySet<SettingsTabId> = new Set(["model", "general", "accounts", "automation"]);
const OTHER_ACCOUNT_ANCHORS: ReadonlySet<string> = new Set(["telegram", "calendar", "mail", "forgejo", "moltbook", "connectors"]);
const ADVANCED_AUTOMATION_ANCHORS: ReadonlySet<string> = new Set(["background-jobs", "workflows", "guardian", "repo-sandbox", "agent-network"]);

function readAdvancedMode(): boolean {
  try { return typeof window !== "undefined" && window.localStorage.getItem(ADVANCED_MODE_STORAGE_KEY) === "1"; }
  catch { return false; }
}

function SettingsFoldGroup({ testId, summary, forceOpen, forceOpenKey, children }: {
  testId: string;
  summary: string;
  forceOpen: boolean;
  forceOpenKey: number;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(forceOpen);
  useEffect(() => {
    setOpen(forceOpen);
  }, [forceOpen]);
  useEffect(() => {
    if (forceOpen && forceOpenKey > 0) setOpen(true);
  }, [forceOpen, forceOpenKey]);
  return (
    <Fold
      data-testid={testId}
      framed
      summary={summary}
      open={open}
      onOpenChange={setOpen}
      bodyClassName="mt-2 flex flex-col gap-4"
    >
      {children}
    </Fold>
  );
}

/**
 * The operator session sits under a closed Details on the General tab
 * (#1280, design section 3): who is signed in, when the session ends, and
 * Refresh and Sign out. It opens only when you open it: a deep link to the
 * General group does not unfold it.
 */
function OperatorSessionDetails({ operatorAuth }: { operatorAuth: OperatorAuth }) {
  const [open, setOpen] = useState(false);
  const localNoLogin = isLocalNoLoginSession(operatorAuth.session);
  return (
    <div className="px-1">
      <SettingsDetails open={open} onToggle={setOpen} summary="Session details" testId="operator-session-details">
        <div className="cockpit-settings-inline-row">
          <div className="cockpit-settings-copy">
            <div className="cockpit-settings-label">Operator session</div>
            <div className="cockpit-settings-note">
              {localNoLogin
                ? <>{operatorAuth.session.principal_id} · <LocalNoLoginBadge /></>
                : <>{operatorAuth.session.principal_id} · expires {new Date(operatorAuth.session.idle_expires_at).toLocaleString()}</>}
            </div>
          </div>
          {!localNoLogin && <div className="flex gap-1">
            <button
              type="button"
              className="cockpit-settings-choice"
              onClick={() => void operatorAuth.refreshSession()}
            >
              Refresh
            </button>
            <button
              type="button"
              className="cockpit-settings-choice"
              onClick={() => void operatorAuth.logout()}
            >
              Sign out
            </button>
          </div>}
        </div>
      </SettingsDetails>
    </div>
  );
}

/**
 * Scroll a sideways-scrolling tab bar so its active tab is visible. Only the
 * bar's scrollLeft moves; scrollIntoView would also scroll the Settings body.
 */
function keepActiveTabInView(bar: HTMLElement) {
  if (bar.scrollWidth <= bar.clientWidth) return;
  const active = bar.querySelector<HTMLElement>('button[aria-pressed="true"]');
  if (!active) return;
  // Position inside the bar's scrolled content, from the rendered boxes.
  const left = active.getBoundingClientRect().left - bar.getBoundingClientRect().left + bar.scrollLeft;
  const right = left + active.getBoundingClientRect().width;
  if (left < bar.scrollLeft) bar.scrollLeft = left;
  else if (right > bar.scrollLeft + bar.clientWidth) bar.scrollLeft = right - bar.clientWidth;
}

export function SettingsPanel() {
  const settingsPanelOpen = useChatStore((s) => s.settingsPanelOpen);
  const setSettingsPanelOpen = useChatStore((s) => s.setSettingsPanelOpen);
  const cockpitHintsEnabled = useChatStore((s) => s.cockpitHintsEnabled);
  const setCockpitHintsEnabled = useChatStore((s) => s.setCockpitHintsEnabled);
  const themePreference = useChatStore((s) => s.themePreference);
  const setThemePreference = useChatStore((s) => s.setThemePreference);
  const onboardingCompleted = useChatStore((s) => s.onboardingCompleted);
  const restartOnboarding = useChatStore((s) => s.restartOnboarding);
  const loadSessions = useChatStore((s) => s.loadSessions);
  const operatorAuth = useOptionalOperatorAuth();

  const [activeSection, setActiveSection] = useState<SettingsTabId>("model");
  const [advancedMode, setAdvancedMode] = useState<boolean>(readAdvancedMode);
  const [activeAnchorName, setActiveAnchorName] = useState<string | null>(null);
  const accountingSessionRef = useRef(operatorAuth?.session);
  accountingSessionRef.current = operatorAuth?.session;
  useEffect(() => {
    const inspectAccounting = (event: { principalId: string; sessionId: string }) => {
      const session = accountingSessionRef.current;
      if (!session || event.principalId !== session.principal_id || event.sessionId !== session.session_id || !(Date.parse(session.absolute_expires_at) > Date.now()) || !(Date.parse(session.idle_expires_at) > Date.now())) return;
      // The cost ledger moved to a Diagnostics fold (#1280 PR 3); the deep link opens it.
      openSettingsSection("cost-ledger");
    };
    appEventBus.on("settings:inspect-accounting", inspectAccounting);
    return () => appEventBus.off("settings:inspect-accounting", inspectAccounting);
  }, []);
  const wasOpenRef = useRef(false);

  // A deep link (#1172: status items name the section that resolves them)
  // survives the open transition, which otherwise resets to the Model tab.
  // Old tab ids resolve to the tab that now holds them (#1280 PR 2).
  const requestedSectionRef = useRef<SettingsTabId | null>(null);
  // A deep link keeps its target in view (#1280 PR 2): a "model-card" focus
  // hint targets the Model card, an anchor the moved panel. The counter makes
  // every request a new anchor.
  const [anchor, setAnchor] = useState<{ count: number; elementId: string } | null>(null);
  const anchorCountRef = useRef(0);
  const bodyRef = useRef<HTMLDivElement>(null);
  const tabBarRef = useRef<HTMLDivElement>(null);
  const tabContentRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const openSection = (event: SettingsOpenSectionEvent | undefined) => {
      const section = settingsSectionFrom(event?.section);
      if (!section) return;
      const target = resolveSettingsSection(section);
      requestedSectionRef.current = target.tab;
      setActiveSection(target.tab);
      setActiveAnchorName(target.anchor ?? null);
      setSettingsPanelOpen(true);
      const elementId = event?.focus === "model-card"
        ? SETTINGS_MODEL_CARD_ID
        : target.anchor ? settingsAnchorId(target.anchor) : null;
      anchorCountRef.current += 1;
      setAnchor(elementId ? { count: anchorCountRef.current, elementId } : null);
    };
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, openSection);
    return () => appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, openSection);
  }, [setSettingsPanelOpen]);

  useLayoutEffect(() => {
    if (settingsPanelOpen && !wasOpenRef.current) {
      setActiveSection(requestedSectionRef.current ?? "model");
    } else if (!settingsPanelOpen && wasOpenRef.current) {
      setActiveSection("model");
      setAnchor(null);
      setActiveAnchorName(null);
    }
    requestedSectionRef.current = null;
    wasOpenRef.current = settingsPanelOpen;
  }, [settingsPanelOpen]);

  useEffect(() => {
    if (!settingsPanelOpen || typeof window === "undefined") return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setSettingsPanelOpen(false);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [settingsPanelOpen, setSettingsPanelOpen]);
  // On a narrow screen the tab bar scrolls sideways (#1280): keep the active
  // tab in view when the tab changes and when the bar resizes.
  useEffect(() => {
    const bar = tabBarRef.current;
    if (!settingsPanelOpen || !bar) return;
    keepActiveTabInView(bar);
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(() => keepActiveTabInView(bar));
    observer?.observe(bar);
    return () => observer?.disconnect();
  }, [activeSection, settingsPanelOpen]);
  // Panels above the target load their data after the tab mounts and push it
  // down. Re-place the target whenever the tab content (or the sticky tab bar)
  // changes size, until the operator scrolls, types, touches or clicks inside
  // Settings (focus arriving by any route counts, #1280 PR 3), switches tab,
  // or closes it. No timer decides when it settles.
  useEffect(() => {
    const body = bodyRef.current;
    if (!settingsPanelOpen || !anchor || !body) return;
    const place = () => {
      const bar = tabBarRef.current;
      if (bar) body.style.setProperty("--settings-tabbar-offset", `${bar.offsetHeight + 8}px`);
      document.getElementById(anchor.elementId)?.scrollIntoView?.({ block: "start" });
    };
    place();
    const release = () => setAnchor((current) => current?.count === anchor.count ? null : current);
    const interactions = ["wheel", "touchstart", "keydown", "pointerdown", "focusin"] as const;
    for (const name of interactions) body.addEventListener(name, release, { passive: true });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(place);
    if (tabContentRef.current) observer?.observe(tabContentRef.current);
    if (tabBarRef.current) observer?.observe(tabBarRef.current);
    return () => {
      for (const name of interactions) body.removeEventListener(name, release);
      observer?.disconnect();
    };
  }, [anchor, settingsPanelOpen, activeSection]);

  if (!settingsPanelOpen) return null;

  const visibleTabs = advancedMode
    ? SETTINGS_TABS
    : SETTINGS_TABS.filter((tab) => SIMPLE_SETTINGS_TABS.has(tab.id) || tab.id === activeSection);

  const toggleAdvancedMode = () => {
    const next = !advancedMode;
    setAdvancedMode(next);
    try { window.localStorage.setItem(ADVANCED_MODE_STORAGE_KEY, next ? "1" : "0"); } catch { /* ignore storage errors */ }
  };

  return (
    <div className="cockpit-modal-shell" data-hud="rpg">
      <button
        type="button"
        className="cockpit-modal-backdrop"
        onClick={() => setSettingsPanelOpen(false)}
        aria-label="Close settings"
      />
      <section className="cockpit-modal-card cockpit-modal-card--settings">
        <div className="cockpit-modal-header">
          <div>
            <div className="cockpit-card-title">Settings</div>
            <div className="cockpit-card-meta">AI, devices &amp; preferences</div>
          </div>
          <div className="flex items-center gap-2">
            <Button
              variant="quiet"
              size="compact"
              data-testid="settings-advanced-toggle"
              aria-pressed={advancedMode}
              onClick={toggleAdvancedMode}
            >
              {advancedMode ? "Hide advanced" : "Show advanced"}
            </Button>
            <button
              type="button"
              className="cockpit-modal-close"
              aria-label="Close settings"
              title="Close settings"
              onClick={() => setSettingsPanelOpen(false)}
            >
              x
            </button>
          </div>
        </div>
        <div ref={bodyRef} className="cockpit-modal-body cockpit-tone-scope cockpit-settings-scope flex flex-col gap-4">
          <div ref={tabBarRef} className="cockpit-settings-tabbar flex flex-wrap gap-1 px-1">
            {visibleTabs.map((section) => (
              <button
                key={section.id}
                type="button"
                className={`border px-2 py-1 text-[12px] uppercase tracking-wider ${
                  activeSection === section.id
                    ? "border-retro-highlight text-retro-highlight"
                    : "border-retro-text/15 text-retro-text/45 hover:text-retro-text"
                }`}
                aria-pressed={activeSection === section.id}
                onClick={() => { setAnchor(null); setActiveAnchorName(null); setActiveSection(section.id); }}
              >
                {section.label}
              </button>
            ))}
          </div>

          <SettingsAnchorTargetContext.Provider value={anchor}>
          <div ref={tabContentRef} className="flex flex-col gap-4">
          {activeSection === "general" && (
          <>
          <SettingsGroup anchor="general">
            <div className="px-1">
              <div className="text-[10px] uppercase tracking-wider text-retro-border font-bold mb-2">
                General
              </div>
              {onboardingCompleted === true && (
                <button
                  onClick={async () => {
                    await restartOnboarding();
                    loadSessions();
                    setSettingsPanelOpen(false);
                  }}
                  className="text-[10px] text-retro-text/60 hover:text-retro-highlight text-left px-1 py-1 uppercase tracking-wider"
                >
                  Restart intro
                </button>
              )}
              <div className="cockpit-settings-inline-row">
                <div className="cockpit-settings-copy">
                  <div className="cockpit-settings-label">Theme</div>
                  <div className="cockpit-settings-note">
                    Choose the guardian surface for this workspace, or follow the system appearance.
                  </div>
                </div>
                <div className="cockpit-settings-choice-group" role="group" aria-label="Theme preference">
                  {(["system", "dark", "light"] as const).map((option) => (
                    <button
                      key={option}
                      type="button"
                      className={`cockpit-settings-choice ${themePreference === option ? "is-active" : ""}`}
                      onClick={() => setThemePreference(option)}
                      aria-pressed={themePreference === option}
                    >
                      {option}
                    </button>
                  ))}
                </div>
              </div>

              <div className="cockpit-settings-inline-row">
                <div className="cockpit-settings-copy">
                  <div className="cockpit-settings-label">Workspace hints</div>
                  <div className="cockpit-settings-note">
                    Show workspace and window guidance across the live workspace.
                  </div>
                </div>
                <button
                  type="button"
                  className={`cockpit-settings-toggle ${cockpitHintsEnabled ? "is-active" : ""}`}
                  onClick={() => setCockpitHintsEnabled(!cockpitHintsEnabled)}
                >
                  {cockpitHintsEnabled ? "On" : "Off"}
                </button>
              </div>

            </div>
            <InterruptionModeToggle />
            {operatorAuth && <OperatorSessionDetails operatorAuth={operatorAuth} />}
          </SettingsGroup>
          {operatorAuth?.session.session_id && (
            <CoachEvidencePanel key={operatorAuth.session.session_id} />
          )}
          <SettingsGroup anchor="memory">
            <MemorySettingsPanel />
          </SettingsGroup>
          {/* "Permissions" was "Policies" (#1280); the "policies" deep link still lands here. */}
          <SettingsFoldGroup
            testId="settings-advanced-permissions"
            summary="Advanced permissions"
            forceOpen={advancedMode || activeAnchorName === "policies"}
            forceOpenKey={anchor?.count ?? 0}
          >
            <SettingsGroup anchor="policies" title="Permissions">
              <ToolPolicyModeToggle />
              <McpPolicyModeToggle />
              <ApprovalModeToggle />
            </SettingsGroup>
          </SettingsFoldGroup>
          </>
          )}

          {activeSection === "accounts" && (
          <>
          {operatorAuth && !isLocalNoLoginSession(operatorAuth.session) &&
            <CoachPhonePairing key={operatorAuth.session.session_id} ownerSessionId={operatorAuth.session.session_id} />}
          {operatorAuth?.session.session_id && (
            <DesktopDaemonPairing
              key={operatorAuth.session.session_id}
              ownerSessionId={operatorAuth.session.session_id}
            />
          )}
          <SettingsGroup anchor="native">
            <DaemonStatus>
              <SelectedContextPairing ownerPrincipalId={operatorAuth?.session.principal_id} ownerSessionId={operatorAuth?.session.session_id}/>
            </DaemonStatus>
          </SettingsGroup>
          <SettingsGroup anchor="github">
            <GitHubConnectionPanel
              ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
              ownerSessionId={operatorAuth?.session.session_id ?? null}
            >
              <GitHubActivityPanel
                ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
                ownerSessionId={operatorAuth?.session.session_id ?? null}
              />
            </GitHubConnectionPanel>
          </SettingsGroup>
          <SettingsFoldGroup
            testId="settings-other-accounts"
            summary="Other connected services (Telegram, Calendar, Mail…)"
            forceOpen={advancedMode || OTHER_ACCOUNT_ANCHORS.has(activeAnchorName ?? "")}
            forceOpenKey={anchor?.count ?? 0}
          >
            {/* One card per account (#1280 PR 4): a status line, at most one button, a closed Details. */}
            <SettingsGroup anchor="telegram">
              <TelegramPairingPanel />
            </SettingsGroup>
            <SettingsGroup anchor="calendar">
              <CalendarConnectionPanel
                service="calendar_readonly"
                ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
                ownerSessionId={operatorAuth?.session.session_id ?? null}
              >
                <CalendarRescheduleProfiles
                  ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
                  ownerSessionId={operatorAuth?.session.session_id ?? null}
                />
              </CalendarConnectionPanel>
            </SettingsGroup>
            <SettingsGroup anchor="mail">
              <MailConnectionPanel
                ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
                ownerSessionId={operatorAuth?.session.session_id ?? null}
              />
            </SettingsGroup>
            <SettingsGroup anchor="forgejo">
              <ForgejoTitlePanel
                ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
                ownerSessionId={operatorAuth?.session.session_id ?? null}
              />
            </SettingsGroup>
            <SettingsGroup anchor="moltbook">
              <MoltbookConnectionPanel
                ownerPrincipalId={operatorAuth?.session.principal_id ?? null}
                ownerSessionId={operatorAuth?.session.session_id ?? null}
              />
            </SettingsGroup>
            <SettingsGroup anchor="connectors">
              <ConnectorAccounts />
            </SettingsGroup>
          </SettingsFoldGroup>
          </>
          )}

          {activeSection === "model" && <ModelTab />}

          {activeSection === "automation" && (
          <>
          {/* The screenshot folder and reports share one artifact-storage read (#1280 PR 3). */}
          <ArtifactStorageScope>{(storage) => (
          <>
          <SettingsGroup anchor="screenshot-folder">
            <ScreenshotFolderPanel storage={storage} />
          </SettingsGroup>
          <SettingsGroup anchor="reports">
            <ReportDeliveryPanel storage={storage} />
          </SettingsGroup>
          </>
          )}</ArtifactStorageScope>
          <SettingsFoldGroup
            testId="settings-advanced-automation"
            summary="Advanced automation & developer sandboxes"
            forceOpen={advancedMode || ADVANCED_AUTOMATION_ANCHORS.has(activeAnchorName ?? "")}
            forceOpenKey={anchor?.count ?? 0}
          >
            <SettingsGroup anchor="background-jobs">
              <BackgroundInferencePanel />
            </SettingsGroup>
            <SettingsGroup anchor="workflows">
              <WorkflowPanel />
            </SettingsGroup>
            <SettingsGroup anchor="guardian">
              <SourceWatchPanel />
            </SettingsGroup>
            <SettingsGroup anchor="repo-sandbox">
              <RepoSandboxPanel />
            </SettingsGroup>
            <SettingsGroup anchor="agent-network">
              <AgentNetworkAllowListPanel />
            </SettingsGroup>
          </SettingsFoldGroup>
          </>
          )}

          {/* Mounted only while Extensions is shown, so its reads wait for the tab (#1280). */}
          {activeSection === "extensions" && <ExtensionsTab />}

          {activeSection === "diagnostics" && <DiagnosticsTab openAnchor={anchor?.elementId ?? null} />}

          </div>
          </SettingsAnchorTargetContext.Provider>

          <div className="flex-1" />
          <div className="text-[9px] text-retro-text/50 px-1 pb-1" data-testid="settings-version">
            Seraph {SERAPH_RELEASE_VERSION}
          </div>
        </div>
      </section>
    </div>
  );
}

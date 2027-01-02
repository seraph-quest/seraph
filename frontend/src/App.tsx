import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  RpgView,
  SeraphPixelApp,
  SettingsDrawer,
  SettingsSection,
  normalizeSettingsDrawerTab,
  resolveKnownSettingsDrawerTab,
} from "@seraph/pixel-ui";
import { SettingsPanel } from "./components/SettingsPanel";
import { useWebSocket } from "./hooks/useWebSocket";
import { useVoiceMode } from "./hooks/useVoiceMode";
import { applyThemePreference } from "./lib/theme";
import { createPixelWebBridge, type WebBridgeDeps } from "./lib/pixelWebBridge";
import { appEventBus } from "./lib/appEventBus";
import {
  SETTINGS_OPEN_SECTION_EVENT,
  openSettingsSection,
  settingsSectionFrom,
  type SettingsOpenSectionEvent,
  type SettingsSectionId,
} from "./lib/settingsNavigation";
import { useChatStore } from "./stores/chatStore";
import { OperatorAuthGate, useOptionalOperatorAuth } from "./components/auth/OperatorAuthGate";
import { InterfaceDomainBlockBanner } from "./components/InterfaceDomainBlockBanner";
import { handleConnectorCallback } from "./lib/connectorCallback";

const LEGACY_WEB_SETTINGS_SECTIONS: ReadonlySet<string> = new Set([
  "cost-ledger",
  "workflows",
  "repo-sandbox",
  "agent-network",
  "background-jobs",
  "screenshot-folder",
  "reports",
  "runtime-host",
  "model-routes",
  "near-text",
  "capability-checks",
  "moltbook",
  "memory",
  "guardian",
]);

function resolveDisplayMode(): "console" | "hud" {
  if (typeof window === "undefined") return "console";
  const params = new URLSearchParams(window.location.search);
  return params.get("mode") === "hud" ? "hud" : "console";
}

function AuthenticatedApp({ mode }: { mode: "console" | "hud" }) {
  const { sendMessage } = useWebSocket();
  const voice = useVoiceMode();
  const operatorAuth = useOptionalOperatorAuth();
  const themePreference = useChatStore((s) => s.themePreference);
  const settingsPanelOpen = useChatStore((s) => s.settingsPanelOpen);
  const setSettingsPanelOpen = useChatStore((s) => s.setSettingsPanelOpen);

  const [settingsSection, setSettingsSection] = useState<SettingsSection>(SettingsSection.General);
  const [settingsFocusTarget, setSettingsFocusTarget] = useState<string | null>(null);
  const [legacySettingsOpen, setLegacySettingsOpen] = useState(false);
  const [requestedView, setRequestedView] = useState<{ view: RpgView; token: number } | null>(null);
  const [requestedSetupOpenToken, setRequestedSetupOpenToken] = useState(0);
  const navTokenRef = useRef(0);
  const pendingLegacySectionRef = useRef<SettingsSectionId | null>(null);
  const forwardingLegacyEventRef = useRef(false);

  const handleOpenSetup = useCallback(() => {
    setSettingsPanelOpen(false);
    setLegacySettingsOpen(false);
    setRequestedSetupOpenToken((n) => n + 1);
  }, [setSettingsPanelOpen]);

  const handleOpenArmory = useCallback(() => {
    setSettingsPanelOpen(false);
    setLegacySettingsOpen(false);
    navTokenRef.current += 1;
    setRequestedView({ view: RpgView.Armory, token: navTokenRef.current });
  }, [setSettingsPanelOpen]);

  const openLegacySettings = useCallback((legacySection?: SettingsSectionId) => {
    pendingLegacySectionRef.current = legacySection ?? null;
    setLegacySettingsOpen(true);
    setSettingsPanelOpen(true);
  }, [setSettingsPanelOpen]);

  const handleOpenSettings = useCallback((section?: SettingsSection | string, focusTarget?: string) => {
    if (typeof section === "string" && LEGACY_WEB_SETTINGS_SECTIONS.has(section)) {
      const legacyTarget = settingsSectionFrom(section) ?? (section === "memory" ? "general" : undefined);
      openLegacySettings(legacyTarget);
      return;
    }
    setLegacySettingsOpen(false);
    setSettingsSection(normalizeSettingsDrawerTab(section));
    setSettingsFocusTarget(focusTarget ?? null);
    setSettingsPanelOpen(true);
  }, [openLegacySettings, setSettingsPanelOpen]);

  useEffect(() => {
    if (!settingsPanelOpen && legacySettingsOpen) {
      setLegacySettingsOpen(false);
    }
  }, [settingsPanelOpen, legacySettingsOpen]);

  useEffect(() => {
    if (!legacySettingsOpen || !pendingLegacySectionRef.current) return;
    const targetSection = pendingLegacySectionRef.current;
    pendingLegacySectionRef.current = null;
    forwardingLegacyEventRef.current = true;
    try {
      openSettingsSection(targetSection);
    } finally {
      forwardingLegacyEventRef.current = false;
    }
  }, [legacySettingsOpen]);

  const depsRef = useRef<WebBridgeDeps>({ sendMessage, voice, onOpenSettings: handleOpenSettings });
  depsRef.current = { sendMessage, voice, onOpenSettings: handleOpenSettings };

  const { bridge, notify } = useMemo(() => createPixelWebBridge(depsRef), []);

  useEffect(() => {
    notify();
  }, [
    notify,
    voice.voiceState,
    voice.speakEnabled,
    voice.voiceError,
    voice.ttsVoice,
    voice.ttsSpeed,
    voice.voiceLanguage,
  ]);

  useEffect(() => {
    void bridge.refreshRuntimeStatus();
    void useChatStore.getState().loadSessions();
    void useChatStore.getState().restoreLastSession();
  }, [bridge]);

  useEffect(() => {
    // #1309: a connector's sign-in comes back to /connectors/callback once.
    if (typeof window === "undefined") return;
    void handleConnectorCallback();
    // #1761/#1607: support deep-link /?settings=connectors&focus=gmail|calendar (e.g. Desktop Google OAuth handoff).
    const params = new URLSearchParams(window.location.search);
    const requestedSettings = params.get("settings");
    const rawFocus = params.get("focus")?.trim().toLowerCase() ?? "";
    const requestedFocus = /^[a-z0-9_-]{1,64}$/.test(rawFocus) ? rawFocus : undefined;
    if (requestedSettings) {
      const knownTab = resolveKnownSettingsDrawerTab(requestedSettings);
      if (knownTab) {
        handleOpenSettings(knownTab, requestedFocus);
      }
    }
  }, [handleOpenSettings]);

  useEffect(() => {
    const handleOpenSectionEvent = (event: SettingsOpenSectionEvent) => {
      if (forwardingLegacyEventRef.current) return;
      handleOpenSettings(event?.section, event?.focus);
    };
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, handleOpenSectionEvent);
    return () => {
      appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, handleOpenSectionEvent);
    };
  }, [handleOpenSettings]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const onCompose = (event: Event) => {
      const detail = (event as CustomEvent<{ message?: string }>).detail;
      const prompt = detail?.message?.trim();
      if (prompt) {
        void bridge.sendMessage(prompt);
      }
    };
    window.addEventListener("seraph-cockpit-compose", onCompose);
    return () => window.removeEventListener("seraph-cockpit-compose", onCompose);
  }, [bridge]);

  useEffect(() => {
    if (typeof document === "undefined") return;

    const root = document.documentElement;
    const media = typeof window !== "undefined" && typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-color-scheme: light)")
      : null;

    const applyTheme = () => {
      applyThemePreference(themePreference, root);
    };

    applyTheme();

    if (themePreference !== "system" || !media) {
      return () => {};
    }

    const handleChange = () => applyTheme();
    if (typeof media.addEventListener === "function") {
      media.addEventListener("change", handleChange);
      return () => media.removeEventListener("change", handleChange);
    }
    media.addListener(handleChange);
    return () => media.removeListener(handleChange);
  }, [themePreference]);

  return (
    <>
      {mode === "console" ? <InterfaceDomainBlockBanner /> : null}
      <SeraphPixelApp
        bridge={bridge}
        mode={mode}
        requestedView={requestedView}
        requestedSetupOpenToken={requestedSetupOpenToken}
      />
      {mode === "console" && settingsPanelOpen && !legacySettingsOpen ? (
        <div className="px-root" style={{ backgroundColor: "transparent" }}>
          <SettingsDrawer
            bridge={bridge}
            open={settingsPanelOpen}
            section={settingsSection}
            focusTarget={settingsFocusTarget}
            onSectionChange={(next, nextFocus) => {
              setSettingsFocusTarget(nextFocus ?? null);
              setSettingsSection(next);
            }}
            onClose={() => {
              setSettingsFocusTarget(null);
              setSettingsPanelOpen(false);
            }}
            onOpenSetup={handleOpenSetup}
            onOpenArmory={handleOpenArmory}
            onOpenProtectedReview={(approval) => {
              if (approval.tool_name === "connector.send") {
                openLegacySettings("connectors");
              } else {
                setSettingsPanelOpen(false);
              }
            }}
            onOwnershipRevoked={() => {
              if (operatorAuth) {
                void operatorAuth.refreshSession();
              } else if (typeof window !== "undefined") {
                window.location.reload();
              }
            }}
          />
        </div>
      ) : null}
      {mode === "console" && legacySettingsOpen ? <SettingsPanel /> : null}
    </>
  );
}

export default function App() {
  const mode = resolveDisplayMode();
  return (
    <OperatorAuthGate showLocalNoLoginBadge={mode !== "hud"}>
      <AuthenticatedApp mode={mode} />
    </OperatorAuthGate>
  );
}

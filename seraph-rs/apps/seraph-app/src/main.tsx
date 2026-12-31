import { StrictMode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  RpgView,
  SeraphPixelApp,
  SettingsDrawer,
  SettingsSection,
  normalizeSettingsDrawerTab,
} from "@seraph/pixel-ui";
import "@seraph/pixel-ui/styles";
import { createTauriHostBridge } from "./tauriBridge";

function DesktopRoot() {
  const mode = useMemo<"console" | "hud">(() => {
    const params = new URLSearchParams(window.location.search);
    return params.get("mode") === "hud" ? "hud" : "console";
  }, []);

  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsSection, setSettingsSection] = useState<SettingsSection>(SettingsSection.General);
  const [settingsFocusTarget, setSettingsFocusTarget] = useState<string | null>(null);
  const [requestedView, setRequestedView] = useState<{ view: RpgView; token: number } | null>(null);
  const [requestedSetupOpenToken, setRequestedSetupOpenToken] = useState(0);
  const navTokenRef = useRef(0);

  const handleOpenSettings = useCallback((section?: string, focusTarget?: string) => {
    setSettingsSection(normalizeSettingsDrawerTab(section));
    setSettingsFocusTarget(focusTarget ?? null);
    setSettingsOpen(true);
  }, []);

  const handleOpenSetup = useCallback(() => {
    setSettingsOpen(false);
    setRequestedSetupOpenToken((n) => n + 1);
  }, []);

  const handleOpenArmory = useCallback(() => {
    setSettingsOpen(false);
    navTokenRef.current += 1;
    setRequestedView({ view: RpgView.Armory, token: navTokenRef.current });
  }, []);

  const { bridge, dispose } = useMemo(
    () =>
      createTauriHostBridge(
        mode === "console" ? { onOpenSettings: handleOpenSettings } : undefined,
      ),
    [mode, handleOpenSettings],
  );

  useEffect(() => {
    if (mode !== "hud") return;
    document.documentElement.classList.add("px-hud-document");
    document.body.classList.add("px-hud-document");
    return () => {
      document.documentElement.classList.remove("px-hud-document");
      document.body.classList.remove("px-hud-document");
    };
  }, [mode]);

  useEffect(() => () => dispose(), [dispose]);

  return (
    <>
      <SeraphPixelApp
        bridge={bridge}
        mode={mode}
        requestedView={requestedView}
        requestedSetupOpenToken={requestedSetupOpenToken}
      />
      {mode === "console" && settingsOpen ? (
        <div className="px-root" style={{ backgroundColor: "transparent" }}>
          <SettingsDrawer
            bridge={bridge}
            open={settingsOpen}
            section={settingsSection}
            focusTarget={settingsFocusTarget}
            onSectionChange={(next, nextFocus) => {
              setSettingsFocusTarget(nextFocus ?? null);
              setSettingsSection(next);
            }}
            onClose={() => {
              setSettingsFocusTarget(null);
              setSettingsOpen(false);
            }}
            onOpenSetup={handleOpenSetup}
            onOpenArmory={handleOpenArmory}
          />
        </div>
      ) : null}
    </>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <DesktopRoot />
  </StrictMode>,
);

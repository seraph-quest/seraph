import { useEffect, useMemo, useState } from "react";
import { PIXEL_NAV_ICONS } from "../assets";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  PixelIconName,
  RpgView,
  ThemeMode,
} from "../types";
import {
  PixelBadge,
  PixelButton,
  PixelIcon,
  PixelTabs,
  VpnConnectivityBanner,
  type PixelTabItem,
} from "../components/primitives";
import { ArmoryView } from "./ArmoryView";
import { CodexView } from "./CodexView";
import { FloatingHudView } from "./FloatingHudView";
import { QuestLogView } from "./QuestLogView";
import { SanctumView } from "./SanctumView";

export interface SeraphPixelAppProps {
  bridge: SeraphHostBridge;
  mode?: "console" | "hud";
  initialView?: RpgView;
}

export function SeraphPixelApp({
  bridge,
  mode = "console",
  initialView = RpgView.Sanctum,
}: SeraphPixelAppProps) {
  const [snapshot, setSnapshot] = useState<ChatSnapshot>(() => bridge.getSnapshot());
  const [activeView, setActiveView] = useState<RpgView>(initialView);
  const [reconnectingVpn, setReconnectingVpn] = useState(false);

  useEffect(() => {
    setSnapshot(bridge.getSnapshot());
    return bridge.subscribe(() => {
      setSnapshot(bridge.getSnapshot());
    });
  }, [bridge]);

  useEffect(() => {
    if (typeof document === "undefined") return;
    const cls = mode === "hud" ? "px-hud-document" : "px-console-document";
    document.documentElement.classList.add(cls);
    document.body.classList.add(cls);
    return () => {
      document.documentElement.classList.remove(cls);
      document.body.classList.remove(cls);
    };
  }, [mode]);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (mode === "hud" && event.key === "Escape") {
        void bridge.hideHud?.();
        return;
      }
      if (event.altKey) {
        if (event.key === "1") setActiveView(RpgView.Sanctum);
        else if (event.key === "2") setActiveView(RpgView.QuestLog);
        else if (event.key === "3") setActiveView(RpgView.Codex);
        else if (event.key === "4") setActiveView(RpgView.Armory);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    const unlistenNavigate = bridge.onNavigateView?.((view) => {
      setActiveView(view);
    });
    const unlistenActionButton = bridge.onActionButtonVoice?.(() => {
      setActiveView(RpgView.Sanctum);
    });
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      unlistenNavigate?.();
      unlistenActionButton?.();
    };
  }, [bridge, mode]);

  const tabs: ReadonlyArray<PixelTabItem<RpgView>> = useMemo(
    () => [
      {
        id: RpgView.Sanctum,
        label: "Sanctum",
        icon: <img src={PIXEL_NAV_ICONS.sanctum} alt="" width={16} height={16} className="px-sprite" />,
      },
      {
        id: RpgView.QuestLog,
        label: "Quest Log",
        icon: <img src={PIXEL_NAV_ICONS.questLog} alt="" width={16} height={16} className="px-sprite" />,
      },
      {
        id: RpgView.Codex,
        label: "Memory",
        icon: <img src={PIXEL_NAV_ICONS.codex} alt="" width={16} height={16} className="px-sprite" />,
      },
      {
        id: RpgView.Armory,
        label: "Armory",
        icon: <img src={PIXEL_NAV_ICONS.armory} alt="" width={16} height={16} className="px-sprite" />,
      },
    ],
    [],
  );

  if (mode === "hud") {
    return (
      <div className="px-root px-root--hud">
        <FloatingHudView bridge={bridge} snapshot={snapshot} />
      </div>
    );
  }

  const nextTheme = snapshot.theme === ThemeMode.Paper ? ThemeMode.Night : ThemeMode.Paper;

  return (
    <div className="px-root px-shell" data-testid="seraph-pixel-app">
      <header className="px-topbar">
        <div className="px-brand">
          <span className="px-brand-wordmark">SERAPH</span>
          {!snapshot.runtimeStatus.ready ? (
            <button
              type="button"
              className="px-badge-btn"
              title="Open Armory to sign in or configure host"
              onClick={() => setActiveView(RpgView.Armory)}
            >
              <PixelBadge tone={BadgeTone.NeedsYou}>{snapshot.runtimeStatus.label}</PixelBadge>
            </button>
          ) : (
            <PixelBadge tone={BadgeTone.Ready}>{snapshot.runtimeStatus.label}</PixelBadge>
          )}
        </div>

        <PixelTabs tabs={tabs} active={activeView} onSelect={setActiveView} />

        <div className="px-topbar-actions">
          <PixelButton
            variant={ButtonVariant.Ghost}
            onClick={() => bridge.setTheme(nextTheme)}
          >
            <span>{snapshot.theme === ThemeMode.Night ? "Sunlit" : "Starlight"}</span>
          </PixelButton>
          {bridge.openSettings ? (
            <PixelButton
              variant={ButtonVariant.Secondary}
              onClick={() => bridge.openSettings?.()}
            >
              <PixelIcon name={PixelIconName.Settings} />
              <span>Settings</span>
            </PixelButton>
          ) : null}
        </div>
      </header>

      <VpnConnectivityBanner
        vpnStatus={snapshot.vpnStatus}
        reconnecting={reconnectingVpn}
        onReconnect={() => {
          setReconnectingVpn(true);
          void Promise.allSettled([
            bridge.refreshVpnConnectivity?.(),
            bridge.refreshRuntimeStatus(),
          ]).finally(() => {
            setReconnectingVpn(false);
          });
        }}
        onOpenArmory={() => setActiveView(RpgView.Armory)}
      />

      <main className="px-main">
        <div className="px-main-inner">
          {activeView === RpgView.Sanctum ? (
            <SanctumView
              bridge={bridge}
              snapshot={snapshot}
              onOpenArmory={() => setActiveView(RpgView.Armory)}
              onNavigateView={setActiveView}
            />
          ) : null}
          {activeView === RpgView.QuestLog ? (
            <QuestLogView
              bridge={bridge}
              onStartCheckInInSanctum={async (prompt) => {
                setActiveView(RpgView.Sanctum);
                await bridge.sendMessage(prompt);
              }}
            />
          ) : null}
          {activeView === RpgView.Codex ? <CodexView bridge={bridge} /> : null}
          {activeView === RpgView.Armory ? (
            <ArmoryView bridge={bridge} currentTheme={snapshot.theme} />
          ) : null}
        </div>
      </main>
    </div>
  );
}

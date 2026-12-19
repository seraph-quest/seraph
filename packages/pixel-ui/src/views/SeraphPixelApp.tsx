import { useEffect, useMemo, useState } from "react";
import { PIXEL_NAV_ICONS } from "../assets";
import { isMobilePairingActive, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  FrameVariant,
  PixelIconName,
  RpgView,
  SettingsSection,
  ThemeMode,
  type AttentionProjection,
  type EdgeRuntimeStatus,
  type MobilePairingSummary,
} from "../types";
import {
  PixelBadge,
  PixelButton,
  PixelFrame,
  PixelIcon,
  PixelTabs,
  VpnConnectivityBanner,
  type PixelTabItem,
} from "../components/primitives";
import { SetupWizardModal } from "../components/SetupWizardModal";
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
  const [inboxUnreadCount, setInboxUnreadCount] = useState(0);
  const [prefillDraft, setPrefillDraft] = useState<string | null>(null);
  const [highlightedInboxItemId, setHighlightedInboxItemId] = useState<string | null>(null);
  const [mobilePaired, setMobilePaired] = useState<boolean>(() =>
    Boolean(bridge.getMobilePairingStatus),
  );
  const [edgeStatus, setEdgeStatus] = useState<EdgeRuntimeStatus | null>(null);
  const [wizardOpen, setWizardOpen] = useState(false);
  const [wizardDismissed, setWizardDismissed] = useState(false);
  const [hotkeyBannerDismissed, setHotkeyBannerDismissed] = useState(false);
  const [pendingPairingLink, setPendingPairingLink] = useState<{
    raw: string;
    summary: MobilePairingSummary;
  } | null>(null);
  const [pairingConfirmBusy, setPairingConfirmBusy] = useState(false);
  const [pairingConfirmError, setPairingConfirmError] = useState<string | null>(null);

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
    const unlistenNotification = bridge.onNotificationClicked?.((deepLink) => {
      if (deepLink === "seraph://view/sanctum") {
        setActiveView(RpgView.Sanctum);
      } else if (deepLink === "seraph://view/quest-log" || deepLink === "seraph://view/inbox") {
        setActiveView(RpgView.QuestLog);
      } else if (deepLink === "seraph://view/codex") {
        setActiveView(RpgView.Codex);
      } else if (deepLink === "seraph://view/armory") {
        setActiveView(RpgView.Armory);
      } else {
        const match = /^seraph:\/\/inbox\/([A-Za-z0-9_-]{1,64})$/.exec(deepLink);
        if (match) {
          setHighlightedInboxItemId(match[1]);
          setActiveView(RpgView.QuestLog);
        }
      }
    });
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      unlistenNavigate?.();
      unlistenActionButton?.();
      unlistenNotification?.();
    };
  }, [bridge, mode]);

  useEffect(() => {
    let cancelled = false;
    void isMobilePairingActive(bridge).then((paired) => {
      if (!cancelled) {
        setMobilePaired(paired);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [bridge]);

  useEffect(() => {
    if (mode !== "console" || !bridge.getEdgeStatus) return;
    let cancelled = false;
    const refreshEdge = () => {
      void bridge.getEdgeStatus?.().then(
        (status) => {
          if (cancelled || !status) return;
          setEdgeStatus(status);
        },
        () => {},
      );
    };
    refreshEdge();
    if (typeof window !== "undefined") {
      window.addEventListener("seraph:config-changed", refreshEdge);
    }
    return () => {
      cancelled = true;
      if (typeof window !== "undefined") {
        window.removeEventListener("seraph:config-changed", refreshEdge);
      }
    };
  }, [bridge, mode]);

  useEffect(() => {
    if (
      mode === "console"
      && !mobilePaired
      && !wizardDismissed
      && edgeStatus?.setupCompleted === false
    ) {
      setWizardOpen(true);
    }
  }, [edgeStatus?.setupCompleted, mobilePaired, mode, wizardDismissed]);

  useEffect(() => {
    if (mode !== "console" || !bridge.onPairingLink) return;
    return bridge.onPairingLink((rawLink) => {
      void (async () => {
        setPairingConfirmError(null);
        if (!bridge.previewMobilePairingInput) {
          setPendingPairingLink(null);
          setPairingConfirmError(
            "Cannot verify pairing link on this build; refusing to save without preview confirmation.",
          );
          return;
        }
        try {
          const summary = await bridge.previewMobilePairingInput(rawLink);
          if (summary?.origin) {
            setPendingPairingLink({ raw: rawLink, summary });
          }
        } catch (err) {
          setPairingConfirmError(
            err instanceof Error ? err.message : "Invalid pairing link.",
          );
        }
      })();
    });
  }, [bridge, mode]);

  const handleRequestPairingConfirm = async (rawLink: string) => {
    setPairingConfirmError(null);
    if (!bridge.previewMobilePairingInput) {
      setPendingPairingLink(null);
      setPairingConfirmError(
        "Cannot verify pairing link on this build; refusing to save without preview confirmation.",
      );
      return;
    }
    try {
      const summary = await bridge.previewMobilePairingInput(rawLink);
      setPendingPairingLink({ raw: rawLink, summary });
    } catch (err) {
      setPendingPairingLink(null);
      setPairingConfirmError(
        err instanceof Error ? err.message : "Invalid pairing link.",
      );
    }
  };

  useEffect(() => {
    if (!pendingPairingLink || typeof window === "undefined") return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !pairingConfirmBusy) {
        event.preventDefault();
        setPendingPairingLink(null);
        setPairingConfirmError(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [pendingPairingLink, pairingConfirmBusy]);

  const handleConfirmPairingLink = async () => {
    if (!pendingPairingLink || !bridge.saveMobilePairing) return;
    setPairingConfirmBusy(true);
    setPairingConfirmError(null);
    try {
      await bridge.saveMobilePairing(pendingPairingLink.raw);
      setPendingPairingLink(null);
      setMobilePaired(true);
    } catch (err) {
      setPairingConfirmError(
        err instanceof Error ? err.message : "Could not save pairing.",
      );
    } finally {
      setPairingConfirmBusy(false);
    }
  };

  useEffect(() => {
    if (mobilePaired || !snapshot.connected) return;
    let cancelled = false;
    void (async () => {
      try {
        const resp = await bridge.apiFetch("/api/guardian/inbox/attention?limit=20", {
          cache: "no-store",
        });
        if (!resp.ok || cancelled) return;
        const data = (await resp.json().catch(() => null)) as Partial<AttentionProjection> | null;
        if (cancelled || !data) return;
        const count =
          typeof data.unread_count === "number"
            ? data.unread_count
            : Array.isArray(data.items)
              ? data.items.length
              : 0;
        setInboxUnreadCount(count);
      } catch {
        // Silent background badge refresh.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bridge, mobilePaired, snapshot.connected]);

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
        badgeCount: inboxUnreadCount > 0 ? inboxUnreadCount : undefined,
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
    [inboxUnreadCount],
  );

  if (mode === "hud") {
    return (
      <div className="px-root px-root--hud">
        <FloatingHudView bridge={bridge} snapshot={snapshot} inboxUnreadCount={inboxUnreadCount} />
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

      {pairingConfirmError && !pendingPairingLink ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-card" data-testid="pairing-link-error-banner">
          <div className="px-row-between">
            <span className="px-muted" role="alert">{pairingConfirmError}</span>
            <PixelButton variant={ButtonVariant.Ghost} onClick={() => setPairingConfirmError(null)}>
              <span>Dismiss</span>
            </PixelButton>
          </div>
        </PixelFrame>
      ) : null}

      {edgeStatus?.hotkeyError && !hotkeyBannerDismissed ? (
        <PixelFrame variant={FrameVariant.Alert} className="px-card" data-testid="hotkey-conflict-banner">
          <div className="px-row-between">
            <span className="px-muted">{edgeStatus.hotkeyError}</span>
            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Secondary}
                onClick={() => setActiveView(RpgView.Armory)}
              >
                <span>Change Talk Key</span>
              </PixelButton>
              <PixelButton
                variant={ButtonVariant.Ghost}
                onClick={() => setHotkeyBannerDismissed(true)}
              >
                <span>Dismiss</span>
              </PixelButton>
            </div>
          </div>
        </PixelFrame>
      ) : null}

      <main className="px-main">
        <div className="px-main-inner">
          {activeView === RpgView.Sanctum ? (
            <SanctumView
              bridge={bridge}
              snapshot={snapshot}
              onOpenArmory={() => setActiveView(RpgView.Armory)}
              onNavigateView={setActiveView}
              prefillDraft={prefillDraft}
              onPrefillConsumed={() => setPrefillDraft(null)}
            />
          ) : null}
          {activeView === RpgView.QuestLog ? (
            <QuestLogView
              bridge={bridge}
              highlightedInboxItemId={highlightedInboxItemId}
              onUnreadCountChange={setInboxUnreadCount}
              onDiscussInSanctum={(prompt) => {
                setPrefillDraft(prompt);
                setActiveView(RpgView.Sanctum);
              }}
              onOpenSanctum={() => setActiveView(RpgView.Sanctum)}
              onStartCheckInInSanctum={async (prompt, options) => {
                if (bridge.sendConfirmedMessage) {
                  const ok = await bridge.sendConfirmedMessage(prompt);
                  if (ok && !options?.stayOnView) {
                    setActiveView(RpgView.Sanctum);
                  }
                  return ok;
                }
                await bridge.sendMessage(prompt);
                if (bridge.getSnapshot().voiceError) {
                  return false;
                }
                if (!options?.stayOnView) {
                  setActiveView(RpgView.Sanctum);
                }
                return true;
              }}
            />
          ) : null}
          {activeView === RpgView.Codex ? <CodexView bridge={bridge} /> : null}
          {activeView === RpgView.Armory ? (
            <ArmoryView
              bridge={bridge}
              currentTheme={snapshot.theme}
              onRunSetupWizard={() => setWizardOpen(true)}
              onScannedPairingInput={handleRequestPairingConfirm}
            />
          ) : null}
        </div>
      </main>

      <SetupWizardModal
        bridge={bridge}
        snapshot={snapshot}
        edgeStatus={edgeStatus}
        open={wizardOpen}
        onClose={() => {
          setWizardOpen(false);
          setWizardDismissed(true);
        }}
        onCompleted={(nextStatus) => {
          if (nextStatus) setEdgeStatus(nextStatus);
          setWizardDismissed(true);
        }}
        onOpenModelSettings={() => {
          setWizardOpen(false);
          setWizardDismissed(true);
          bridge.openSettings?.(SettingsSection.Model);
        }}
        onOpenArmory={() => {
          setWizardOpen(false);
          setWizardDismissed(true);
          setActiveView(RpgView.Armory);
        }}
      />

      {pendingPairingLink ? (
        <div
          className="px-drawer-backdrop"
          data-testid="pairing-link-confirm-modal"
          onClick={(event) => {
            if (event.target === event.currentTarget && !pairingConfirmBusy) {
              setPendingPairingLink(null);
              setPairingConfirmError(null);
            }
          }}
        >
          <PixelFrame
            variant={FrameVariant.Gold}
            className="px-card"
            role="dialog"
            aria-modal="true"
            aria-label="Confirm iPhone Pairing"
          >
            <h2 className="px-title">Pair with {pendingPairingLink.summary.origin}?</h2>
            <div className="px-muted">
              Only confirm if you just scanned this QR code from your own Seraph computer.
            </div>
            {pairingConfirmError ? (
              <div className="px-muted" role="alert">{pairingConfirmError}</div>
            ) : null}
            <div className="px-row-gap">
              <PixelButton
                variant={ButtonVariant.Primary}
                disabled={pairingConfirmBusy}
                onClick={() => void handleConfirmPairingLink()}
              >
                <span>{pairingConfirmBusy ? "Pairing..." : "Confirm Pairing"}</span>
              </PixelButton>
              <PixelButton
                variant={ButtonVariant.Ghost}
                disabled={pairingConfirmBusy}
                onClick={() => {
                  setPendingPairingLink(null);
                  setPairingConfirmError(null);
                }}
              >
                <span>Cancel</span>
              </PixelButton>
            </div>
          </PixelFrame>
        </div>
      ) : null}
    </div>
  );
}

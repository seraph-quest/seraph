import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { isMobilePairingActive, type ChatSnapshot, type SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  CatalogSearchKind,
  CockpitOverlayMode,
  CompanionState,
  FrameVariant,
  HostPlatform,
  MessageKind,
  PixelIconName,
  RpgView,
  SettingsSection,
  TalkKeyPreset,
  ThemeMode,
  type AttentionProjection,
  type CatalogSearchEntry,
  type EdgeRuntimeStatus,
  type MobilePairingSummary,
} from "../types";
import {
  COMPANION_STATE_LABELS,
  PixelBadge,
  PixelButton,
  PixelFrame,
  PixelIcon,
  PixelSegmentedControl,
  PixelTabs,
  SeraphMark,
  VpnConnectivityBanner,
  type PixelTabItem,
} from "../components/primitives";
import { CommandSearchModal } from "../components/CommandSearchModal";
import { CoachConsoleModal } from "../components/CoachConsoleModal";
import { SystemMapCanvas, SystemMapVariant } from "../components/SystemMapCanvas";
import { SetupWizardModal } from "../components/SetupWizardModal";
import { humanizeToolName } from "../lib/humanErrors";
import { ArmoryView, SystemSubTab } from "./ArmoryView";
import { CodexView } from "./CodexView";
import { FloatingHudView } from "./FloatingHudView";
import { QuestLogTab, QuestLogView } from "./QuestLogView";
import { SanctumView, deriveCompanionState } from "./SanctumView";

const OVERLAY_MODE_STORAGE_KEY = "seraph.cockpit_overlay_mode";

interface OverlayModeOption {
  mode: CockpitOverlayMode;
  label: string;
  title: string;
}

const OVERLAY_MODE_OPTIONS: ReadonlyArray<OverlayModeOption> = [
  {
    mode: CockpitOverlayMode.Companion,
    label: "Companion",
    title: "Companion stage alongside chat",
  },
  {
    mode: CockpitOverlayMode.DeepWork,
    label: "Focus",
    title: "Distraction-free full console",
  },
];

function isCockpitMode(value: unknown): value is CockpitOverlayMode.Companion | CockpitOverlayMode.DeepWork {
  return value === CockpitOverlayMode.Companion || value === CockpitOverlayMode.DeepWork;
}

function readStoredOverlayMode(): CockpitOverlayMode {
  if (typeof window === "undefined") {
    return CockpitOverlayMode.Companion;
  }
  try {
    const raw = window.localStorage.getItem(OVERLAY_MODE_STORAGE_KEY);
    if (raw === CockpitOverlayMode.Zen) {
      return CockpitOverlayMode.Companion;
    }
    return isCockpitMode(raw) ? raw : CockpitOverlayMode.Companion;
  } catch {
    return CockpitOverlayMode.Companion;
  }
}

export function deriveCompanionActivityLabel(
  snapshot: ChatSnapshot,
  companionState: CompanionState,
  pendingApprovalsCount: number,
  inboxUnreadCount: number,
): string {
  if (pendingApprovalsCount > 0) {
    return `${pendingApprovalsCount} pending approval${pendingApprovalsCount === 1 ? "" : "s"}`;
  }
  if (snapshot.voiceError) {
    return "Voice needs attention";
  }
  if (companionState === CompanionState.Alert) {
    return "Needs you";
  }
  if (!snapshot.connected) {
    const runtimeLabel = snapshot.runtimeStatus.label.trim();
    const lower = runtimeLabel.toLowerCase();
    return !snapshot.runtimeStatus.ready
      && runtimeLabel
      && lower !== "seraph ready"
      && lower !== "ready"
      && lower !== "hangar ready"
      && lower !== "offline"
      ? runtimeLabel
      : "Host disconnected";
  }
  if (!snapshot.runtimeStatus.ready) {
    return snapshot.runtimeStatus.detail?.trim() || "Check setup in System";
  }
  for (let i = snapshot.messages.length - 1; i >= 0; i -= 1) {
    const msg = snapshot.messages[i];
    if (msg.kind === MessageKind.Tool && msg.toolCard?.status === "running") {
      return `Using ${humanizeToolName(msg.toolCard.toolName)}`;
    }
  }
  if (inboxUnreadCount > 0) {
    return `${inboxUnreadCount} unread in Work`;
  }
  if (companionState === CompanionState.Idle) {
    return "Standing by";
  }
  return COMPANION_STATE_LABELS[companionState];
}

export interface SeraphPixelAppProps {
  bridge: SeraphHostBridge;
  mode?: "console" | "hud";
  initialView?: RpgView;
  requestedView?: { view: RpgView; token: number } | null;
  requestedSetupOpenToken?: number;
}

export function SeraphPixelApp({
  bridge,
  mode = "console",
  initialView = RpgView.Sanctum,
  requestedView = null,
  requestedSetupOpenToken = 0,
}: SeraphPixelAppProps) {
  const [snapshot, setSnapshot] = useState<ChatSnapshot>(() => bridge.getSnapshot());
  const [activeView, setActiveView] = useState<RpgView>(initialView);
  const [overlayMode, setOverlayMode] = useState<CockpitOverlayMode>(() => readStoredOverlayMode());
  const [pendingApprovalsCount, setPendingApprovalsCount] = useState(0);
  const overlayModeRef = useRef<CockpitOverlayMode>(overlayMode);
  overlayModeRef.current = overlayMode;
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
  const [searchOpen, setSearchOpen] = useState(false);
  const [coachOpen, setCoachOpen] = useState(false);
  const [coachSeamActive, setCoachSeamActive] = useState(false);
  const lastRequestedViewTokenRef = useRef<number | null>(null);
  const lastSetupTokenRef = useRef<number>(requestedSetupOpenToken);
  const [requestedQuestTab, setRequestedQuestTab] = useState<{
    tab: QuestLogTab;
    token: number;
    focusTarget?: string | null;
  } | null>(null);
  const [requestedArmorySubTab, setRequestedArmorySubTab] = useState<{
    tab: SystemSubTab;
    token: number;
    focusTarget?: string | null;
  } | null>(null);
  const subTabTokenRef = useRef(0);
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

  const selectOverlayMode = useCallback((next: CockpitOverlayMode) => {
    const normalized = next === CockpitOverlayMode.Zen ? CockpitOverlayMode.Companion : next;
    overlayModeRef.current = normalized;
    setOverlayMode(normalized);
    try {
      window.localStorage.setItem(OVERLAY_MODE_STORAGE_KEY, normalized);
    } catch {
      // Storage unavailable (private/restricted WebView).
    }
  }, []);

  const navigateToView = useCallback((view: RpgView) => {
    if (view !== RpgView.QuestLog) {
      setRequestedQuestTab(null);
    }
    if (view !== RpgView.Armory) {
      setRequestedArmorySubTab(null);
    }
    setActiveView(view);
  }, []);

  const handleSelectSearchEntry = useCallback(
    (entry: CatalogSearchEntry) => {
      if (entry.target_section && bridge.openSettings) {
        bridge.openSettings(entry.target_section as SettingsSection, entry.focus_target ?? undefined);
        return;
      }
      if (entry.target_view === RpgView.QuestLog) {
        if (
          entry.focus_target?.startsWith("routine:")
          || entry.kind === CatalogSearchKind.Routine
          || entry.kind === CatalogSearchKind.Blueprint
        ) {
          subTabTokenRef.current += 1;
          setRequestedQuestTab({
            tab: QuestLogTab.Routines,
            token: subTabTokenRef.current,
            focusTarget: entry.focus_target ?? null,
          });
        }
        navigateToView(RpgView.QuestLog);
      } else if (entry.target_view === RpgView.Codex) {
        navigateToView(RpgView.Codex);
      } else if (entry.target_view === RpgView.Armory) {
        if (
          entry.focus_target?.startsWith("tool:")
          || entry.kind === CatalogSearchKind.Tool
        ) {
          subTabTokenRef.current += 1;
          setRequestedArmorySubTab({
            tab: SystemSubTab.McpTools,
            token: subTabTokenRef.current,
            focusTarget: entry.focus_target ?? null,
          });
        }
        navigateToView(RpgView.Armory);
      } else if (entry.target_view === RpgView.Sanctum) {
        navigateToView(RpgView.Sanctum);
      } else if (bridge.openSettings) {
        bridge.openSettings(SettingsSection.General, entry.focus_target ?? undefined);
      }
    },
    [bridge, navigateToView],
  );

  useEffect(() => {
    if (typeof window === "undefined") return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (mode === "hud" && event.key === "Escape") {
        void bridge.hideHud?.();
        return;
      }
      if (
        mode === "console"
        && (event.metaKey || event.ctrlKey)
        && !event.altKey
        && !event.shiftKey
        && (event.code === "KeyK" || event.key === "k" || event.key === "K")
      ) {
        const target = event.target as HTMLElement | null;
        const tag = target?.tagName?.toLowerCase();
        if (
          tag === "input"
          || tag === "textarea"
          || tag === "select"
          || target?.isContentEditable
          || (typeof document !== "undefined" && Boolean(document.querySelector('[data-recording-hotkey="true"]')))
        ) {
          return;
        }
        event.preventDefault();
        setSearchOpen((prev) => !prev);
        return;
      }
      if (
        mode === "console"
        && event.altKey
        && !event.ctrlKey
        && !event.metaKey
        && (event.code === "KeyZ" || event.key === "z" || event.key === "Z")
      ) {
        const target = event.target as HTMLElement | null;
        const tag = target?.tagName?.toLowerCase();
        if (tag === "input" || tag === "textarea" || tag === "select" || target?.isContentEditable) {
          return;
        }
        event.preventDefault();
        selectOverlayMode(
          overlayModeRef.current === CockpitOverlayMode.DeepWork
            ? CockpitOverlayMode.Companion
            : CockpitOverlayMode.DeepWork,
        );
        return;
      }
      if (event.altKey) {
        if (event.key === "1") navigateToView(RpgView.Sanctum);
        else if (event.key === "2") navigateToView(RpgView.QuestLog);
        else if (event.key === "3") navigateToView(RpgView.Codex);
        else if (event.key === "4") navigateToView(RpgView.Armory);
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    const unlistenNavigate = bridge.onNavigateView?.((view) => {
      navigateToView(view);
    });
    const unlistenActionButton = bridge.onActionButtonVoice?.(() => {
      navigateToView(RpgView.Sanctum);
    });
    const unlistenNotification = bridge.onNotificationClicked?.((deepLink) => {
      if (deepLink === "seraph://view/sanctum") {
        navigateToView(RpgView.Sanctum);
      } else if (deepLink === "seraph://view/quest-log" || deepLink === "seraph://view/inbox") {
        navigateToView(RpgView.QuestLog);
      } else if (deepLink === "seraph://view/codex") {
        navigateToView(RpgView.Codex);
      } else if (deepLink === "seraph://view/armory") {
        navigateToView(RpgView.Armory);
      } else {
        const match = /^seraph:\/\/inbox\/([A-Za-z0-9_-]{1,64})$/.exec(deepLink);
        if (match) {
          setHighlightedInboxItemId(match[1]);
          navigateToView(RpgView.QuestLog);
        }
      }
    });
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
      unlistenNavigate?.();
      unlistenActionButton?.();
      unlistenNotification?.();
    };
  }, [bridge, mode, navigateToView, selectOverlayMode]);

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
    if (!requestedView || requestedView.token === lastRequestedViewTokenRef.current) return;
    lastRequestedViewTokenRef.current = requestedView.token;
    navigateToView(requestedView.view);
  }, [requestedView, navigateToView]);

  useEffect(() => {
    if (requestedSetupOpenToken === lastSetupTokenRef.current) return;
    lastSetupTokenRef.current = requestedSetupOpenToken;
    setWizardOpen(true);
  }, [requestedSetupOpenToken]);

  useEffect(() => {
    if (
      mode === "console"
      && !mobilePaired
      && !wizardDismissed
      && edgeStatus?.setupCompleted === false
      && (
        bridge.platform === HostPlatform.Web
        || (edgeStatus?.hasOperatorSession !== true && !snapshot.connected)
      )
    ) {
      setWizardOpen(true);
    }
  }, [bridge.platform, edgeStatus?.hasOperatorSession, edgeStatus?.setupCompleted, mobilePaired, mode, snapshot.connected, wizardDismissed]);

  useEffect(() => {
    if (mode !== "console" || mobilePaired || !snapshot.connected) {
      setCoachSeamActive(false);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const resp = await bridge.apiFetch("/api/runtime/status", { cache: "no-store" });
        if (cancelled) return;
        if (!resp.ok) {
          setCoachSeamActive(false);
          return;
        }
        const data = (await resp.json().catch(() => null)) as {
          capability_runtime?: {
            seams?: Array<{ domain?: string; state?: string }>;
          };
        } | null;
        if (cancelled) return;
        const active = Boolean(
          data?.capability_runtime?.seams?.some(
            (seam) => seam.domain === "seraph.coach.v1" && seam.state === "active",
          ),
        );
        setCoachSeamActive(active);
      } catch {
        if (!cancelled) setCoachSeamActive(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bridge, mobilePaired, snapshot.connected]);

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
        label: "Chat",
        icon: <PixelIcon name={PixelIconName.Sanctum} />,
      },
      {
        id: RpgView.QuestLog,
        label: "Work",
        icon: <PixelIcon name={PixelIconName.QuestLog} />,
        badgeCount: inboxUnreadCount > 0 ? inboxUnreadCount : undefined,
      },
      {
        id: RpgView.Codex,
        label: "Memory",
        icon: <PixelIcon name={PixelIconName.Codex} />,
      },
      {
        id: RpgView.Armory,
        label: "System",
        icon: <PixelIcon name={PixelIconName.Armory} />,
      },
    ],
    [inboxUnreadCount],
  );

  const companionState = useMemo(() => deriveCompanionState(snapshot), [snapshot]);

  if (mode === "hud") {
    return (
      <div className="px-root px-root--hud">
        <FloatingHudView bridge={bridge} snapshot={snapshot} inboxUnreadCount={inboxUnreadCount} />
      </div>
    );
  }

  const nextTheme = snapshot.theme === ThemeMode.Paper ? ThemeMode.Night : ThemeMode.Paper;
  const isCompanionChat =
    activeView === RpgView.Sanctum && overlayMode === CockpitOverlayMode.Companion;

  return (
    <div
      className={`px-root px-shell px-shell--world px-shell--mode-${overlayMode}`}
      data-testid="seraph-pixel-app"
      data-overlay-mode={overlayMode}
      data-view={activeView}
    >
      <div
        className="px-ambient-sanctuary"
        data-testid="companion-ambient-backdrop"
        aria-hidden="true"
      />

      <header className="px-topbar px-topbar--floating">
        <div className="px-brand">
          <SeraphMark size={22} className="px-brand-mark" />
          <span className="px-brand-wordmark">SERAPH</span>
          {!snapshot.runtimeStatus.ready ? (
            <button
              type="button"
              className="px-badge-btn px-brand-status-btn"
              title={`Open System to sign in or configure host — ${snapshot.runtimeStatus.label}`}
              onClick={() => navigateToView(RpgView.Armory)}
            >
              <PixelBadge tone={BadgeTone.NeedsYou} className="px-brand-status">
                {snapshot.runtimeStatus.label}
              </PixelBadge>
            </button>
          ) : (
            <PixelBadge
              tone={BadgeTone.Ready}
              className="px-brand-status"
              title={snapshot.runtimeStatus.label}
            >
              {snapshot.runtimeStatus.label}
            </PixelBadge>
          )}
        </div>

        <PixelTabs tabs={tabs} active={activeView} onSelect={navigateToView} />

        <div className="px-topbar-actions">
          {activeView === RpgView.Sanctum ? (
            <PixelSegmentedControl
              ariaLabel="Overlay mode"
              value={overlayMode}
              onChange={selectOverlayMode}
              options={OVERLAY_MODE_OPTIONS.map((opt) => ({
                value: opt.mode,
                label: opt.label,
                title: opt.title,
                testId: `overlay-mode-${opt.mode}`,
              }))}
            />
          ) : null}
          {bridge.toggleHud ? (
            <PixelButton
              variant={ButtonVariant.Ghost}
              data-testid="topbar-hud-toggle"
              aria-label="Toggle floating voice HUD"
              title="Show or hide the floating voice HUD"
              onClick={() => void bridge.toggleHud?.()}
            >
              <span>HUD</span>
            </PixelButton>
          ) : null}
          <PixelButton
            variant={ButtonVariant.Ghost}
            onClick={() => bridge.setTheme(nextTheme)}
          >
            <span>{snapshot.theme === ThemeMode.Night ? "Marble" : "Obsidian"}</span>
          </PixelButton>
          <PixelButton
            variant={ButtonVariant.Ghost}
            data-testid="topbar-search-button"
            aria-label="Search Seraph"
            title="Universal search (Cmd+K / Ctrl+K)"
            onClick={() => setSearchOpen(true)}
          >
            <span>Search</span>
          </PixelButton>
          {coachSeamActive ? (
            <PixelButton
              variant={ButtonVariant.Ghost}
              data-testid="topbar-coach-button"
              onClick={() => setCoachOpen(true)}
            >
              <span>Coach</span>
            </PixelButton>
          ) : null}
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

      <div className="px-shell-banners">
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
          onOpenArmory={() => navigateToView(RpgView.Armory)}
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
                {bridge.updateHudConfig ? (
                  <>
                    {([
                      TalkKeyPreset.CtrlSpace,
                      TalkKeyPreset.OptionS,
                      TalkKeyPreset.CmdShiftSpace,
                    ] as const).map((preset) => (
                      <PixelButton
                        key={preset}
                        variant={ButtonVariant.Secondary}
                        data-testid={`hotkey-preset-${preset}`}
                        onClick={() => {
                          void bridge.updateHudConfig?.({ hotkey: preset }).then((next) => {
                            setEdgeStatus(next);
                            if (!next.hotkeyError) {
                              setHotkeyBannerDismissed(true);
                            }
                          }).catch(() => {
                            void bridge.getEdgeStatus?.().then((fresh) => {
                              setEdgeStatus(fresh);
                            }).catch(() => {});
                          });
                        }}
                      >
                        <span>{preset}</span>
                      </PixelButton>
                    ))}
                  </>
                ) : null}
                <PixelButton
                  variant={ButtonVariant.Secondary}
                  onClick={() => navigateToView(RpgView.Armory)}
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
      </div>

      <main className="px-main">
        <div
          className={
            activeView === RpgView.Sanctum
              ? `px-main-inner px-main-inner--sanctum px-main-inner--${overlayMode}`
              : "px-main-inner"
          }
        >
          {activeView === RpgView.Sanctum ? (
            <div className={isCompanionChat ? "px-companion-layout" : "px-focus-layout"}>
              {isCompanionChat ? (
                <div
                  className="px-companion-canvas-layer"
                  data-testid="companion-astrolabe-layer"
                >
                  <SystemMapCanvas
                    variant={SystemMapVariant.CompanionCanvas}
                    bridge={bridge}
                    snapshot={snapshot}
                    companionState={companionState}
                    rms={snapshot.voiceRms}
                    paused={activeView !== RpgView.Sanctum}
                    pendingApprovalsCount={pendingApprovalsCount}
                    onOpenControls={() => navigateToView(RpgView.Armory)}
                    onOpenSettings={
                      bridge.openSettings
                        ? (section, focusTarget) => bridge.openSettings?.(section, focusTarget)
                        : undefined
                    }
                  />
                </div>
              ) : null}
              <SanctumView
                bridge={bridge}
                snapshot={snapshot}
                overlayMode={overlayMode}
                onRequestOverlayMode={selectOverlayMode}
                onPendingApprovalsChange={setPendingApprovalsCount}
                onOpenArmory={() => navigateToView(RpgView.Armory)}
                prefillDraft={prefillDraft}
                onPrefillConsumed={() => setPrefillDraft(null)}
              />
            </div>
          ) : null}
          {activeView === RpgView.QuestLog ? (
            <QuestLogView
              bridge={bridge}
              highlightedInboxItemId={highlightedInboxItemId}
              requestedSubTab={requestedQuestTab}
              onUnreadCountChange={setInboxUnreadCount}
              onDiscussInSanctum={(prompt) => {
                setPrefillDraft(prompt);
                setActiveView(RpgView.Sanctum);
              }}
              onOpenSanctum={() => setActiveView(RpgView.Sanctum)}
              onOpenConnectors={
                bridge.openSettings
                  ? (focusTarget) => bridge.openSettings?.(SettingsSection.Connectors, focusTarget)
                  : undefined
              }
              onOpenSettings={
                bridge.openSettings
                  ? (section, focusTarget) => bridge.openSettings?.(section, focusTarget)
                  : undefined
              }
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
              snapshot={snapshot}
              pendingApprovalsCount={pendingApprovalsCount}
              currentTheme={snapshot.theme}
              requestedSubTab={requestedArmorySubTab}
              onRunSetupWizard={() => setWizardOpen(true)}
              onScannedPairingInput={handleRequestPairingConfirm}
              onOpenSettings={
                bridge.openSettings
                  ? (section, focusTarget) => bridge.openSettings?.(section, focusTarget)
                  : undefined
              }
            />
          ) : null}
        </div>
      </main>

      <CommandSearchModal
        bridge={bridge}
        open={searchOpen}
        onClose={() => setSearchOpen(false)}
        onSelectEntry={handleSelectSearchEntry}
      />

      {coachSeamActive ? (
        <CoachConsoleModal
          bridge={bridge}
          open={coachOpen}
          onClose={() => setCoachOpen(false)}
        />
      ) : null}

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
          navigateToView(RpgView.Armory);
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

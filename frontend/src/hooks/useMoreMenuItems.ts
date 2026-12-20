import { useMemo } from "react";
import type { Dispatch, SetStateAction } from "react";

import type { CockpitMenuItem } from "../components/cockpit/CockpitMoreMenu";
import { COCKPIT_PANES } from "../components/cockpit/layouts";
import type { CockpitSection } from "../stores/cockpitLayoutStore";
import type { ExtensionStudioState } from "./useExtensionStudio";

export interface MoreMenuItemsInputs {
  activeSection: CockpitSection;
  chatDockOpen: boolean;
  setChatDockOpen: (open: boolean) => void;
  newSession: () => void;
  onboardingCompleted: boolean | null;
  onSkipOnboarding: (() => void | boolean | Promise<boolean | void>) | undefined;
  handleSkipOnboarding: () => Promise<void>;
  setQuestPanelOpen: (open: boolean) => void;
  setPaletteOpen: Dispatch<SetStateAction<boolean>>;
  studio: Pick<ExtensionStudioState, "setStudioOpen" | "setStudioSelectedId" | "studioEntries">;
  visiblePaneCount: number;
  setAdvancedWorkspaceOpen: Dispatch<SetStateAction<boolean>>;
  setWindowsMenuOpen: Dispatch<SetStateAction<boolean>>;
}

export function useMoreMenuItems({
  activeSection,
  chatDockOpen,
  setChatDockOpen,
  newSession,
  onboardingCompleted,
  onSkipOnboarding,
  handleSkipOnboarding,
  setQuestPanelOpen,
  setPaletteOpen,
  studio,
  visiblePaneCount,
  setAdvancedWorkspaceOpen,
  setWindowsMenuOpen,
}: MoreMenuItemsInputs): CockpitMenuItem[] {
  const moreMenuItems = useMemo<CockpitMenuItem[]>(() => {
    const items: CockpitMenuItem[] = [
      {
        id: "toggle-chat",
        group: "Conversation",
        label: chatDockOpen ? "Hide conversation" : "Show conversation",
        shortcut: "⇧C",
        onSelect: () => setChatDockOpen(!chatDockOpen),
      },
      {
        id: "start-fresh",
        group: "Conversation",
        label: "Start fresh",
        description: "Open a blank thread; earlier threads stay listed.",
        onSelect: () => newSession(),
      },
    ];
    if (onboardingCompleted === false && onSkipOnboarding) {
      items.push({
        id: "skip-onboarding",
        group: "Conversation",
        label: "Skip onboarding",
        description: "Open the full workspace without the setup questions.",
        onSelect: () => void handleSkipOnboarding(),
      });
    }
    if (activeSection !== "goals") {
      items.push({
        id: "priorities",
        group: "Tools",
        label: "Priorities overlay",
        description: "Glance at goals without leaving this section.",
        shortcut: "⇧Q",
        onSelect: () => setQuestPanelOpen(true),
      });
    }
    items.push(
      {
        id: "palette",
        group: "Tools",
        label: "Capability palette",
        description: "Run capabilities, workflows and repair actions.",
        shortcut: "⌘K",
        onSelect: () => setPaletteOpen(true),
      },
      {
        id: "studio",
        group: "Tools",
        label: "Extension studio",
        description: "Validate and author extensions, workflows, skills and MCP config.",
        onSelect: () => {
          studio.setStudioSelectedId(studio.studioEntries[0]?.id ?? null);
          studio.setStudioOpen(true);
        },
      },
      {
        id: "windows",
        group: "Workspace",
        label: "Workspace windows",
        description: `Advanced draggable panes and layouts (${visiblePaneCount}/${COCKPIT_PANES.length} shown).`,
        shortcut: "⇧1–3",
        onSelect: () => {
          setAdvancedWorkspaceOpen(true);
          setWindowsMenuOpen(true);
        },
      },
    );
    return items;
  }, [
    activeSection,
    chatDockOpen,
    handleSkipOnboarding,
    newSession,
    onSkipOnboarding,
    onboardingCompleted,
    setChatDockOpen,
    setQuestPanelOpen,
    studio.studioEntries,
    visiblePaneCount,
  ]);
  return moreMenuItems;
}
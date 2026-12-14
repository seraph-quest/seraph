import { type Dispatch, type RefObject, type SetStateAction, useEffect } from "react";
import { useCockpitLayoutStore } from "../../../stores/cockpitLayoutStore";

export interface CockpitWindowEventsInputs {
  inputRef: RefObject<HTMLTextAreaElement | null>;
  setComposer: Dispatch<SetStateAction<string>>;
  paletteOpen: boolean;
  setPaletteOpen: Dispatch<SetStateAction<boolean>>;
  windowsMenuOpen: boolean;
  windowsMenuRef: RefObject<HTMLDivElement | null>;
  setWindowsMenuOpen: Dispatch<SetStateAction<boolean>>;
}

/**
 * Window listeners: composer focus and drafts, the palette event and Escape, and closing the
 * windows drawer on an outside press. Called where the effects used to sit. Moved verbatim from CockpitView (#1529).
 */
export function useCockpitWindowEvents({
  inputRef, setComposer, paletteOpen, setPaletteOpen, windowsMenuOpen, windowsMenuRef, setWindowsMenuOpen,
}: CockpitWindowEventsInputs) {
  useEffect(() => {
    // Shift+C reveals the conversation dock when collapsed, then focuses it.
    const focusComposer = () => {
      if (!useCockpitLayoutStore.getState().chatDockOpen) {
        useCockpitLayoutStore.getState().setChatDockOpen(true);
        window.setTimeout(() => inputRef.current?.focus(), 0);
        return;
      }
      inputRef.current?.focus();
    };
    window.addEventListener("seraph-cockpit-focus-composer", focusComposer as EventListener);
    return () => {
      window.removeEventListener("seraph-cockpit-focus-composer", focusComposer as EventListener);
    };
  }, []);

  useEffect(() => {
    const handleCompose = (event: Event) => {
      const message = (event as CustomEvent<{ message?: string }>).detail?.message?.trim();
      if (!message) return;
      setComposer(message);
      inputRef.current?.focus();
    };

    window.addEventListener("seraph-cockpit-compose", handleCompose as EventListener);
    return () => {
      window.removeEventListener("seraph-cockpit-compose", handleCompose as EventListener);
    };
  }, []);

  useEffect(() => {
    const openPalette = () => setPaletteOpen(true);
    window.addEventListener("seraph-cockpit-open-palette", openPalette as EventListener);
    return () => {
      window.removeEventListener("seraph-cockpit-open-palette", openPalette as EventListener);
    };
  }, []);

  useEffect(() => {
    if (!paletteOpen) return;
    const handleEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setPaletteOpen(false);
      }
    };
    window.addEventListener("keydown", handleEscape);
    return () => window.removeEventListener("keydown", handleEscape);
  }, [paletteOpen]);

  useEffect(() => {
    if (!windowsMenuOpen) return;
    const handlePointerDown = (event: PointerEvent) => {
      if (!windowsMenuRef.current?.contains(event.target as Node)) {
        setWindowsMenuOpen(false);
      }
    };
    window.addEventListener("pointerdown", handlePointerDown);
    return () => window.removeEventListener("pointerdown", handlePointerDown);
  }, [windowsMenuOpen]);
}

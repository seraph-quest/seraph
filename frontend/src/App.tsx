import { useEffect, useMemo, useRef } from "react";
import { SeraphPixelApp } from "@seraph/pixel-ui";
import { SettingsPanel } from "./components/SettingsPanel";
import { useWebSocket } from "./hooks/useWebSocket";
import { useVoiceMode } from "./hooks/useVoiceMode";
import { applyThemePreference } from "./lib/theme";
import { createPixelWebBridge, type WebBridgeDeps } from "./lib/pixelWebBridge";
import { useChatStore } from "./stores/chatStore";
import { OperatorAuthGate } from "./components/auth/OperatorAuthGate";
import { InterfaceDomainBlockBanner } from "./components/InterfaceDomainBlockBanner";
import { handleConnectorCallback } from "./lib/connectorCallback";

function resolveDisplayMode(): "console" | "hud" {
  if (typeof window === "undefined") return "console";
  const params = new URLSearchParams(window.location.search);
  return params.get("mode") === "hud" ? "hud" : "console";
}

function AuthenticatedApp({ mode }: { mode: "console" | "hud" }) {
  const { sendMessage } = useWebSocket();
  const voice = useVoiceMode();
  const themePreference = useChatStore((s) => s.themePreference);

  const depsRef = useRef<WebBridgeDeps>({ sendMessage, voice });
  depsRef.current = { sendMessage, voice };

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
    if (typeof window !== "undefined") void handleConnectorCallback();
  }, []);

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
      <SeraphPixelApp bridge={bridge} mode={mode} />
      {mode === "console" ? <SettingsPanel /> : null}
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

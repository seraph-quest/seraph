import { StrictMode, useEffect, useMemo } from "react";
import { createRoot } from "react-dom/client";
import { SeraphPixelApp } from "@seraph/pixel-ui";
import "@seraph/pixel-ui/styles";
import { createTauriHostBridge } from "./tauriBridge";

function DesktopRoot() {
  const mode = useMemo<"console" | "hud">(() => {
    const params = new URLSearchParams(window.location.search);
    return params.get("mode") === "hud" ? "hud" : "console";
  }, []);

  const { bridge, dispose } = useMemo(() => createTauriHostBridge(), []);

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

  return <SeraphPixelApp bridge={bridge} mode={mode} />;
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <DesktopRoot />
  </StrictMode>,
);

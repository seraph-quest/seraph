// CI canary for #1493 (frontend-only path); throwaway, never merged.
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "./styles/tokens.css";
import App from "./App";
import { applyThemePreference, readThemePreference } from "./lib/theme";
import "./index.css";
import "./styles/floor.css";

applyThemePreference(readThemePreference());

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <App />
  </StrictMode>
);

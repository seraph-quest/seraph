type PageLocation = Pick<Location, "protocol" | "hostname" | "host">;

const isLoopbackHost = (hostname: string) => hostname === "localhost" || hostname === "127.0.0.1";

// Plain-HTTP loopback pages are the managed dev stack (Vite on :3001, backend
// on :8004). Any https: page, loopback included, is a production cockpit served
// behind its HTTPS ingress (native host #1138): API and socket are same-origin.
export const resolveWsUrl = (location: PageLocation | undefined): string => {
  if (!location) {
    return "ws://localhost:8004/ws/chat";
  }
  if (location.protocol === "https:") {
    return `wss://${location.host}/ws/chat`;
  }
  if (isLoopbackHost(location.hostname)) {
    return `ws://${location.hostname}:8004/ws/chat`;
  }
  return `ws://${location.host}/ws/chat`;
};

export const resolveApiUrl = (location: PageLocation | undefined): string => {
  if (!location) {
    return "http://localhost:8004";
  }
  if (location.protocol !== "https:" && isLoopbackHost(location.hostname)) {
    return `http://${location.hostname}:8004`;
  }
  return "";
};

const pageLocation = () => (typeof window === "undefined" ? undefined : window.location);

const configuredApiUrl = import.meta.env.VITE_API_URL;

export const API_URL = configuredApiUrl === "/api" ? "" : configuredApiUrl || resolveApiUrl(pageLocation());
export const WS_URL = import.meta.env.VITE_WS_URL || resolveWsUrl(pageLocation());

export const WALK_DURATION_MS = 800;
export const SPEECH_DISPLAY_MS = 3000;
export const WS_RECONNECT_DELAY_MS = 3000;
export const WS_PING_INTERVAL_MS = 30000;

// Percentage-based positions for animation state machine (fallback)
export const POSITIONS = {
  bench: 50,
} as const;

// Native tool names (static fallback — dynamic tools loaded from API)
export const TOOL_NAMES = {
  WEB_SEARCH: "web_search",
  READ_FILE: "read_file",
  WRITE_FILE: "write_file",
  FILL_TEMPLATE: "fill_template",
  SHELL_EXECUTE: "shell_execute",
  BROWSE_WEBPAGE: "browse_webpage",
  VIEW_SOUL: "view_soul",
  UPDATE_SOUL: "update_soul",
  CREATE_GOAL: "create_goal",
  UPDATE_GOAL: "update_goal",
  GET_GOALS: "get_goals",
  GET_GOAL_PROGRESS: "get_goal_progress",
  STORE_SECRET: "store_secret",
  GET_SECRET: "get_secret",
  LIST_SECRETS: "list_secrets",
  DELETE_SECRET: "delete_secret",
} as const;

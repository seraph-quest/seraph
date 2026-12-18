import seraphIdlePng from "./pixel/seraph-idle.png";
import seraphListeningPng from "./pixel/seraph-listening.png";
import seraphThinkingPng from "./pixel/seraph-thinking.png";
import seraphSpeakingPng from "./pixel/seraph-speaking.png";
import seraphAlertPng from "./pixel/seraph-alert.png";
import iconTodayPng from "./pixel/icon-today.png";
import iconJournalPng from "./pixel/icon-journal.png";
import iconReportsPng from "./pixel/icon-reports.png";
import iconSettingsPng from "./pixel/icon-settings.png";
import bannerSunlitPng from "./pixel/banner-sunlit.png";
import bannerStarlightPng from "./pixel/banner-starlight.png";

export const PIXEL_SPRITES = {
  idle: seraphIdlePng,
  listening: seraphListeningPng,
  thinking: seraphThinkingPng,
  speaking: seraphSpeakingPng,
  alert: seraphAlertPng,
  active: seraphListeningPng,
} as const;

export const PIXEL_NAV_ICONS = {
  sanctum: iconTodayPng,
  questLog: iconJournalPng,
  codex: iconReportsPng,
  armory: iconSettingsPng,
} as const;

export const PIXEL_BANNERS = {
  sunlit: bannerSunlitPng,
  starlight: bannerStarlightPng,
} as const;

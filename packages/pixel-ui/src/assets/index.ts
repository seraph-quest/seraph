import seraphIdlePng from "./pixel/seraph-idle.png";
import seraphIdle1Png from "./pixel/seraph-idle-1.png";
import seraphIdle2Png from "./pixel/seraph-idle-2.png";
import seraphIdleLeftPng from "./pixel/seraph-idle-left.png";
import seraphIdleRightPng from "./pixel/seraph-idle-right.png";
import seraphListeningPng from "./pixel/seraph-listening.png";
import seraphListening1Png from "./pixel/seraph-listening-1.png";
import seraphThinkingPng from "./pixel/seraph-thinking.png";
import seraphThinking1Png from "./pixel/seraph-thinking-1.png";
import seraphSpeakingPng from "./pixel/seraph-speaking.png";
import seraphSpeaking1Png from "./pixel/seraph-speaking-1.png";
import seraphAlertPng from "./pixel/seraph-alert.png";
import seraphAlert1Png from "./pixel/seraph-alert-1.png";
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

export const PIXEL_SPRITE_FRAMES = {
  idle: [
    seraphIdlePng,
    seraphIdle1Png,
    seraphIdleRightPng,
    seraphIdleRightPng,
    seraphIdlePng,
    seraphIdle2Png,
    seraphIdlePng,
    seraphIdleLeftPng,
    seraphIdleLeftPng,
    seraphIdle1Png,
  ],
  listening: [seraphListeningPng, seraphListening1Png],
  thinking: [seraphThinkingPng, seraphThinking1Png],
  speaking: [seraphSpeakingPng, seraphSpeaking1Png],
  alert: [seraphAlertPng, seraphAlert1Png],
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

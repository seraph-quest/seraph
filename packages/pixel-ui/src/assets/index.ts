import seraphIdlePng from "./pixel/seraph-idle.png";
import seraphIdle1Png from "./pixel/seraph-idle-1.png";
import seraphIdle2Png from "./pixel/seraph-idle-2.png";
import seraphIdleWonderPng from "./pixel/seraph-idle-wonder.png";
import seraphWalkR1Png from "./pixel/seraph-walk-r1.png";
import seraphWalkR2Png from "./pixel/seraph-walk-r2.png";
import seraphWalkR3Png from "./pixel/seraph-walk-r3.png";
import seraphWalkL1Png from "./pixel/seraph-walk-l1.png";
import seraphWalkL2Png from "./pixel/seraph-walk-l2.png";
import seraphWalkL3Png from "./pixel/seraph-walk-l3.png";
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
import villageGladeSunlitPng from "./pixel/village-glade-sunlit.png";
import villageGladeStarlightPng from "./pixel/village-glade-starlight.png";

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
    seraphIdleWonderPng,
    seraphIdlePng,
    seraphIdle2Png,
    seraphIdlePng,
  ],
  listening: [seraphListeningPng, seraphListening1Png],
  thinking: [seraphThinkingPng, seraphThinking1Png],
  speaking: [seraphSpeakingPng, seraphSpeaking1Png],
  alert: [seraphAlertPng, seraphAlert1Png],
} as const;

export const PIXEL_WALK_FRAMES = {
  right: [seraphWalkR1Png, seraphWalkR2Png, seraphWalkR3Png, seraphWalkR2Png],
  left: [seraphWalkL1Png, seraphWalkL2Png, seraphWalkL3Png, seraphWalkL2Png],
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

export const PIXEL_VILLAGE_BACKDROPS = {
  sunlit: villageGladeSunlitPng,
  starlight: villageGladeStarlightPng,
} as const;

import seraphIdlePng from "./pixel/seraph-idle.png";
import seraphActivePng from "./pixel/seraph-active.png";
import seraphAlertPng from "./pixel/seraph-alert.png";
import iconTodayPng from "./pixel/icon-today.png";
import iconJournalPng from "./pixel/icon-journal.png";
import iconReportsPng from "./pixel/icon-reports.png";
import iconSettingsPng from "./pixel/icon-settings.png";

export const PIXEL_SPRITES = {
  idle: seraphIdlePng,
  active: seraphActivePng,
  alert: seraphAlertPng,
} as const;

export const PIXEL_NAV_ICONS = {
  sanctum: iconTodayPng,
  questLog: iconJournalPng,
  codex: iconReportsPng,
  armory: iconSettingsPng,
} as const;

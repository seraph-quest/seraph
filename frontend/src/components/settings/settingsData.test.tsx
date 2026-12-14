import { describe, expect, it } from "vitest";

import { FALLBACK_SCREEN_ANALYSIS_SETTINGS, settingsFromScreenAnalysis } from "./settingsData";

describe("settingsFromScreenAnalysis", () => {
  // #1339 and #1341: the env flags are retired; boot refuses a non-default value, so the
  // fallback must never point an operator at them. The composition patch rows are the controls.
  it("names the patch rows, not the retired env flags, as the controls", () => {
    const settings = settingsFromScreenAnalysis(FALLBACK_SCREEN_ANALYSIS_SETTINGS);

    expect(settings.screenshot_folder?.control_row).toEqual({
      auto_ingest_enabled: "seraph.scheduler.v1#screenshot_folder_ingest",
    });
    expect(settings.screenshot_folder?.control_env).not.toHaveProperty("auto_ingest_enabled");
    expect(settings.screenshot_folder?.control_env).toEqual({
      path: "SERAPH_SCREENSHOT_FOLDER",
      auto_ingest_interval: "SCREENSHOT_FOLDER_INGEST_INTERVAL_MIN",
      auto_ingest_limit: "SCREENSHOT_FOLDER_INGEST_LIMIT",
    });
    expect(settings.reports.control_row).toEqual({ enabled: "seraph.scheduler.v1#end_of_day_report" });
    expect(settings.reports.control_env).toEqual({
      archive_dir: "REPORT_ARCHIVE_DIR",
      llm: "END_OF_DAY_REPORT_LLM_ENABLED",
    });
    const text = JSON.stringify(settings);
    expect(text).not.toContain("SCREENSHOT_FOLDER_INGEST_ENABLED");
    expect(text).not.toContain("END_OF_DAY_REPORT_ENABLED");
  });
});

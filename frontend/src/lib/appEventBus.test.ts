import { describe, expect, it, vi } from "vitest";

import { SETTINGS_OPEN_SECTION_EVENT } from "./settingsNavigation";
import { appEventBus } from "./appEventBus";

describe("appEventBus", () => {
  it("delivers a typed approval-resume payload to its listener", () => {
    const resumed = vi.fn();
    appEventBus.on("approval-resume", resumed);
    appEventBus.emit("approval-resume", { sessionId: null, message: "resume now" });
    expect(resumed).toHaveBeenCalledWith({ sessionId: null, message: "resume now" });
    appEventBus.off("approval-resume", resumed);
  });

  it("delivers the attention and accounting payloads on their own channels", () => {
    const focus = vi.fn();
    const accounting = vi.fn();
    appEventBus.on("attention:inspect-goal", focus);
    appEventBus.on("settings:inspect-accounting", accounting);
    appEventBus.emit("attention:inspect-goal", { principalId: "owner", sessionId: "root", goalId: "goal", goalRevision: 2, programmeId: null });
    appEventBus.emit("settings:inspect-accounting", { principalId: "owner", sessionId: "root" });
    expect(focus).toHaveBeenCalledWith({ principalId: "owner", sessionId: "root", goalId: "goal", goalRevision: 2, programmeId: null });
    expect(accounting).toHaveBeenCalledWith({ principalId: "owner", sessionId: "root" });
    expect(focus).not.toHaveBeenCalledWith({ principalId: "owner", sessionId: "root" });
    appEventBus.off("attention:inspect-goal", focus);
    appEventBus.off("settings:inspect-accounting", accounting);
  });

  it("opens a settings section through the named event", () => {
    const opened = vi.fn();
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, opened);
    appEventBus.emit(SETTINGS_OPEN_SECTION_EVENT, { section: "connectors" });
    expect(opened).toHaveBeenCalledWith({ section: "connectors" });
    appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, opened);
  });

  it("notifies every listener on a channel and stops notifying after off", () => {
    const first = vi.fn();
    const second = vi.fn();
    appEventBus.on("approval-resume", first);
    appEventBus.on("approval-resume", second);
    appEventBus.emit("approval-resume", { sessionId: "s", message: "m" });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);
    appEventBus.off("approval-resume", first);
    appEventBus.off("approval-resume", second);
    appEventBus.emit("approval-resume", { sessionId: "s", message: "m" });
    expect(first).toHaveBeenCalledTimes(1);
    expect(second).toHaveBeenCalledTimes(1);
  });

  it("passes undefined to listeners when emitted without a payload", () => {
    const heard = vi.fn();
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, heard);
    appEventBus.emit(SETTINGS_OPEN_SECTION_EVENT);
    expect(heard).toHaveBeenCalledWith(undefined);
    appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, heard);
  });

  it("ignores off for a listener that was never registered", () => {
    const listener = vi.fn();
    expect(() => appEventBus.off("approval-resume", listener)).not.toThrow();
  });
});
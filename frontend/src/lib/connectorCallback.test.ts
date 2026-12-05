import { describe, expect, it, vi } from "vitest";
import { handleConnectorCallback } from "./connectorCallback";
import { connectorsApi } from "./connectorsApi";
import { appEventBus } from "./appEventBus";
import { SETTINGS_OPEN_SECTION_EVENT } from "./settingsNavigation";

function setup(path: string, search: string) {
  const location = { pathname: path, search } as Location;
  const history = { replaceState: vi.fn() } as unknown as History;
  const api = { ...connectorsApi, callback: vi.fn(async (_body: { state: string; code?: string; error?: string }) => ({ connection: {}, finished: true })) };
  return { location, history, api };
}

describe("handleConnectorCallback", () => {
  it("hands the provider's answer to the backend once, after clearing it from the address bar", async () => {
    const { location, history, api } = setup("/connectors/callback", "?state=" + "s".repeat(43) + "&code=abc");
    const opened = vi.fn();
    appEventBus.on(SETTINGS_OPEN_SECTION_EVENT, opened);
    expect(await handleConnectorCallback(location, history, api as unknown as typeof connectorsApi)).toBe(true);
    appEventBus.off(SETTINGS_OPEN_SECTION_EVENT, opened);
    expect(history.replaceState).toHaveBeenCalledWith(null, "", "/");
    expect(api.callback).toHaveBeenCalledTimes(1);
    expect(api.callback.mock.calls[0][0]).toMatchObject({ code: "abc" });
    expect(opened).toHaveBeenCalledWith({ section: "connectors" });
  });

  it("ends the login when the provider sent no code, and ignores other paths", async () => {
    const declined = setup("/connectors/callback", "?state=abc&error=access_denied");
    await handleConnectorCallback(declined.location, declined.history, declined.api as unknown as typeof connectorsApi);
    expect(declined.api.callback).toHaveBeenCalledWith({ state: "abc", error: "access_denied" });
    const long = setup("/connectors/callback", "?state=abc&error=" + "e".repeat(400));
    await handleConnectorCallback(long.location, long.history, long.api as unknown as typeof connectorsApi);
    expect(long.api.callback).toHaveBeenCalledWith({ state: "abc", error: "e".repeat(256) });
    const other = setup("/", "?state=abc&code=x");
    expect(await handleConnectorCallback(other.location, other.history, other.api as unknown as typeof connectorsApi)).toBe(false);
    expect(other.api.callback).not.toHaveBeenCalled();
    expect(other.history.replaceState).not.toHaveBeenCalled();
  });
});

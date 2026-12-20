import { describe, expect, it } from "vitest";
import {
  HumanErrorAction,
  HumanErrorKind,
  humanizeError,
  humanizeReadinessReason,
  humanizeToolName,
} from "./humanErrors";

describe("humanErrors", () => {
  it("maps HTTP auth, forbidden, conflict, not found, and server errors without masking blocks", () => {
    const auth = humanizeError("HTTP error: 401 Unauthorized", 401);
    expect(auth.kind).toBe(HumanErrorKind.Auth);
    expect(auth.action).toBe(HumanErrorAction.SignIn);
    expect(auth.retryable).toBe(false);

    const expired = humanizeError("Pairing expired — please re-pair");
    expect(expired.kind).toBe(HumanErrorKind.Auth);
    expect(expired.title).toBe("Device Pairing Expired");

    const forbidden = humanizeError("HTTP error: 403 Forbidden", 403);
    expect(forbidden.kind).toBe(HumanErrorKind.Forbidden);
    expect(forbidden.retryable).toBe(false);

    const conflict = humanizeError("Revision conflict", 409);
    expect(conflict.kind).toBe(HumanErrorKind.Conflict);
    expect(conflict.action).toBe(HumanErrorAction.Reload);

    const revoked = humanizeError("browser_profile_revoked", 409);
    expect(revoked.kind).toBe(HumanErrorKind.Forbidden);
    expect(revoked.title).toBe("Browser Profile Revoked");
    expect(revoked.retryable).toBe(false);

    const killSwitch = humanizeError("browser_profile_kill_switch_active", 409);
    expect(killSwitch.kind).toBe(HumanErrorKind.Forbidden);
    expect(killSwitch.title).toBe("Browser Kill Switch Active");
    expect(killSwitch.retryable).toBe(false);

    const active = humanizeError("browser_profile_session_active", 409);
    expect(active.kind).toBe(HumanErrorKind.Conflict);
    expect(active.title).toBe("Browser Session Active");

    const unclosed = humanizeError("browser_profile_session_unclosed", 409);
    expect(unclosed.kind).toBe(HumanErrorKind.Conflict);
    expect(unclosed.title).toBe("Previous Session Unclosed");

    const notFound = humanizeError("Not found", 404);
    expect(notFound.kind).toBe(HumanErrorKind.NotFound);

    const badGw = humanizeError("Voice socket failed: 502 Bad Gateway", 502);
    expect(badGw.kind).toBe(HumanErrorKind.BackendUnavailable);
    expect(badGw.retryable).toBe(false);

    const unavailable = humanizeError("Service unavailable", 503);
    expect(unavailable.kind).toBe(HumanErrorKind.BackendUnavailable);

    const timeout = humanizeError("Gateway timeout", 504);
    expect(timeout.kind).toBe(HumanErrorKind.Timeout);
    expect(timeout.retryable).toBe(false);
  });

  it("maps management_only, consent, model policy, offline, mic, speech, and unknown fallbacks", () => {
    expect(humanizeError("management_only active").kind).toBe(HumanErrorKind.ManagementOnly);
    expect(humanizeError("blocked by policy consent required").kind).toBe(HumanErrorKind.ConsentRequired);
    expect(humanizeError("consent required for microphone").kind).toBe(HumanErrorKind.ConsentRequired);
    expect(humanizeError("consent required for microphone").retryable).toBe(false);
    expect(humanizeError("authentication_required").kind).toBe(HumanErrorKind.Auth);
    expect(humanizeError("authentication_required").retryable).toBe(false);
    const openrouter = humanizeError("OpenRouter is disabled");
    expect(openrouter.kind).toBe(HumanErrorKind.ModelUnavailable);
    expect(openrouter.summary).toMatch(/disabled by policy/i);
    const openrouterPolicy = humanizeError("OpenRouter blocked by policy");
    expect(openrouterPolicy.kind).toBe(HumanErrorKind.ModelUnavailable);
    expect(openrouterPolicy.summary).toMatch(/disabled by policy/i);
    expect(humanizeError("Connection refused").kind).toBe(HumanErrorKind.Offline);
    expect(humanizeError("Voice socket failed: closed").kind).toBe(HumanErrorKind.VoiceSocket);
    expect(humanizeError("Microphone permission denied").kind).toBe(HumanErrorKind.Microphone);
    expect(humanizeError("Microphone device not found").kind).toBe(HumanErrorKind.Microphone);
    expect(humanizeError("Speech recognition failed").kind).toBe(HumanErrorKind.Speech);
    expect(humanizeError("attestation failed").kind).toBe(HumanErrorKind.Unknown);

    const unknown = humanizeError("weird_internal_boom");
    expect(unknown.kind).toBe(HumanErrorKind.Unknown);
    expect(unknown.summary).toBe("weird_internal_boom");
  });

  it("humanizes readiness reasons and tool names cleanly", () => {
    expect(humanizeReadinessReason("management_only")).toMatch(/management-only/i);
    expect(humanizeReadinessReason("configuration_required")).toMatch(/Model Settings/i);
    expect(humanizeReadinessReason("401 unauthorized timeout")).toMatch(/Sign in is required/i);
    expect(humanizeReadinessReason("openrouter profile_missing")).toMatch(/OpenRouter is disabled/i);
    expect(humanizeReadinessReason("custom reason")).toBe("custom reason");

    expect(humanizeToolName("get_goals")).toBe("Read goals");
    expect(humanizeToolName("http-request")).toBe("Fetch webpage");
    expect(humanizeToolName("connector.send")).toBe("Send external message");
    expect(humanizeToolName("custom_plugin.sync-items")).toBe("Custom plugin sync items");
    expect(humanizeToolName("")).toBe("Run helper");
  });
});

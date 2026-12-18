import { useMemo, useState, type FormEvent } from "react";
import type { ChatSnapshot, SeraphHostBridge } from "../runtime/hostBridge";
import {
  BadgeTone,
  ButtonVariant,
  CompanionState,
  FrameVariant,
  MessageKind,
  PixelIconName,
} from "../types";
import {
  COMPANION_STATE_LABELS,
  CompanionPortrait,
  PixelBadge,
  PixelButton,
  PixelFrame,
  PixelIcon,
  PixelWaveform,
} from "../components/primitives";
import { deriveCompanionState } from "./SanctumView";

export interface FloatingHudViewProps {
  bridge: SeraphHostBridge;
  snapshot: ChatSnapshot;
}

export function FloatingHudView({ bridge, snapshot }: FloatingHudViewProps) {
  const [draft, setDraft] = useState("");
  const companionState = useMemo(() => deriveCompanionState(snapshot), [snapshot]);
  const isVoiceCapturing = snapshot.voiceState === CompanionState.Listening;
  const isVoiceActive =
    snapshot.voiceState === CompanionState.Listening
    || snapshot.voiceState === CompanionState.Thinking
    || snapshot.voiceState === CompanionState.Speaking;

  const latestAgentMessage = useMemo(() => {
    for (let i = snapshot.messages.length - 1; i >= 0; i -= 1) {
      const msg = snapshot.messages[i];
      if (msg.kind === MessageKind.Agent || msg.kind === MessageKind.Error) {
        return msg;
      }
    }
    return null;
  }, [snapshot.messages]);

  const recentTools = useMemo(
    () => snapshot.messages.filter((msg) => msg.kind === MessageKind.Tool && msg.toolCard).slice(-2),
    [snapshot.messages],
  );

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    const trimmed = draft.trim();
    if (!trimmed) return;
    setDraft("");
    await bridge.sendMessage(trimmed);
  };

  const handleVoiceToggle = async () => {
    if (isVoiceCapturing) {
      await bridge.stopVoiceInput();
      return;
    }
    if (isVoiceActive) {
      await bridge.bargeIn();
      return;
    }
    await bridge.startVoiceInput();
  };

  const stateTone =
    companionState === CompanionState.Alert
      ? BadgeTone.NeedsYou
      : isVoiceActive
        ? BadgeTone.Working
        : BadgeTone.Ready;

  return (
    <div className="px-hud-shell" data-testid="floating-hud-view">
      <PixelFrame variant={FrameVariant.Hud} className="px-hud-panel px-hud-pop">
        <div className="px-hud-stage">
          <div className={`px-hud-reticle px-hud-reticle--${companionState}`}>
            <CompanionPortrait state={companionState} rms={snapshot.voiceRms} size={64} />
          </div>

          <div className="px-hud-telemetry">
            <div className="px-row-between">
              <span className="px-title">Seraph HUD</span>
              <div className="px-row-gap">
                <PixelBadge tone={stateTone}>
                  {COMPANION_STATE_LABELS[companionState]}
                </PixelBadge>
                <span className="px-keycap">⌥ Space</span>
              </div>
            </div>
            <PixelWaveform rms={snapshot.voiceRms} state={companionState} />
          </div>

          <div className="px-hud-controls">
            <div className="px-row-gap">
              <PixelButton
                variant={isVoiceCapturing ? ButtonVariant.Danger : ButtonVariant.Primary}
                aria-label={isVoiceCapturing ? "Stop Voice" : "Push to Talk"}
                onClick={() => void handleVoiceToggle()}
              >
                <PixelIcon name={isVoiceCapturing ? PixelIconName.MicOff : PixelIconName.Mic} />
                <span>{isVoiceCapturing ? "Stop" : "Talk"}</span>
              </PixelButton>
              {isVoiceActive || snapshot.busy ? (
                <PixelButton
                  variant={ButtonVariant.Danger}
                  aria-label="Barge In"
                  onClick={() => void bridge.bargeIn()}
                >
                  <PixelIcon name={PixelIconName.Stop} />
                </PixelButton>
              ) : null}
              {bridge.hideHud ? (
                <PixelButton
                  variant={ButtonVariant.Ghost}
                  aria-label="Hide HUD"
                  onClick={() => void bridge.hideHud?.()}
                >
                  <PixelIcon name={PixelIconName.Close} />
                </PixelButton>
              ) : null}
            </div>
            {bridge.expandToConsole ? (
              <PixelButton
                variant={ButtonVariant.Secondary}
                onClick={() => void bridge.expandToConsole?.()}
              >
                <PixelIcon name={PixelIconName.Expand} />
                <span>Expand to Full RPG Console</span>
              </PixelButton>
            ) : null}
          </div>
        </div>

        {snapshot.partialTranscript ? (
          <div className="px-muted" data-testid="hud-partial-transcript">
            Hearing: {snapshot.partialTranscript}
          </div>
        ) : null}

        {recentTools.map((toolMsg) => (
          <div key={toolMsg.id} className="px-tool-card">
            <span className="px-label">
              [{toolMsg.toolCard?.toolName}] {toolMsg.toolCard?.summary}
            </span>
          </div>
        ))}

        {latestAgentMessage ? (
          <div className="px-hud-response" role="status">
            {latestAgentMessage.content}
          </div>
        ) : null}

        {snapshot.voiceError ? (
          <div className="px-muted" role="alert">
            {snapshot.voiceError}
          </div>
        ) : null}

        <form onSubmit={(e) => void handleSubmit(e)} className="px-composer-row">
          <input
            type="text"
            className="px-input"
            aria-label="Ask Seraph from HUD"
            placeholder="Hold ⌥ Space to speak, or type to Seraph..."
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
          />
          <PixelButton type="submit" variant={ButtonVariant.Primary} disabled={!draft.trim()}>
            <PixelIcon name={PixelIconName.Send} />
          </PixelButton>
        </form>
      </PixelFrame>
    </div>
  );
}

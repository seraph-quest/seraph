import { useFocusEffect } from "expo-router";
import { useCallback, useEffect, useRef, useState } from "react";
import { View } from "react-native";
import { api, readable } from "../../api";
import { useSettings } from "../../settings";
import { openCoachThread } from "../../start";
import type { ThreadSummary } from "../../contract";
import { Body, Button, Card, Heading, Label, Notice } from "../../components/ui";
import { Input, NeedsPairing, Page } from "../../components/Page";
import { getSeraphVoiceNative } from "../../voiceNative";
import {
  listSeraphSessions,
  loadSeraphSessionMessages,
  SeraphVoiceClient,
  type MobileChatItem,
  type MobileSessionSummary,
  type MobileVoiceState,
} from "../../voiceClient";

export default function ChatScreen() {
  const { pairing } = useSettings();
  const [sessions, setSessions] = useState<MobileSessionSummary[]>([]);
  const [coachThreads, setCoachThreads] = useState<{ pairingId: string; list: ThreadSummary[] } | null>(null);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<MobileChatItem[]>([]);
  const [draft, setDraft] = useState("");
  const [voiceState, setVoiceState] = useState<MobileVoiceState>("idle");
  const [speakReplies, setSpeakReplies] = useState(true);
  const [error, setError] = useState("");

  const clientRef = useRef<SeraphVoiceClient | null>(null);
  const streamingIdRef = useRef<string | null>(null);

  useEffect(() => {
    if (!pairing) {
      clientRef.current?.close();
      clientRef.current = null;
      return;
    }
    const client = new SeraphVoiceClient(pairing, {
      onStateChange: setVoiceState,
      onTranscript: (text) => {
        if (!text.trim()) return;
        streamingIdRef.current = null;
        setMessages((prev) => [...prev, { id: `u-${Date.now()}`, role: "user", content: text }]);
      },
      onDelta: (delta) => {
        if (!delta) return;
        setMessages((prev) => {
          const streamId = streamingIdRef.current;
          if (!streamId) {
            const nextId = `a-${Date.now()}`;
            streamingIdRef.current = nextId;
            return [...prev, { id: nextId, role: "assistant", content: delta }];
          }
          return prev.map((m) => (m.id === streamId ? { ...m, content: m.content + delta } : m));
        });
      },
      onFinal: (content, sessionId) => {
        if (sessionId) setActiveSessionId(sessionId);
        const streamId = streamingIdRef.current;
        streamingIdRef.current = null;
        if (!content) return;
        setMessages((prev) => {
          if (streamId) {
            return prev.map((m) => (m.id === streamId ? { ...m, content } : m));
          }
          return [...prev, { id: `a-${Date.now()}`, role: "assistant", content }];
        });
      },
      onInterrupted: () => {
        streamingIdRef.current = null;
      },
      onError: (msg) => {
        streamingIdRef.current = null;
        setError(msg);
      },
    });
    clientRef.current = client;
    return () => {
      client.close();
      if (clientRef.current === client) clientRef.current = null;
    };
  }, [pairing]);

  useFocusEffect(useCallback(() => {
    if (!pairing) return;
    let active = true;
    setError("");
    void Promise.allSettled([listSeraphSessions(pairing), api.threads(pairing)]).then(([sessRes, coachRes]) => {
      if (!active) return;
      if (sessRes.status === "fulfilled") {
        setSessions(sessRes.value);
      }
      if (coachRes.status === "fulfilled") {
        setCoachThreads({ pairingId: pairing.pairing_id, list: coachRes.value });
      } else if (sessRes.status === "rejected") {
        setError(readable(coachRes.reason));
      }
    });
    return () => { active = false; };
  }, [pairing]));

  const sendTypedTurn = async () => {
    const text = draft.trim();
    if (!text || !clientRef.current) return;
    setError("");
    setDraft("");
    streamingIdRef.current = null;
    setMessages((prev) => [...prev, { id: `u-${Date.now()}`, role: "user", content: text }]);
    try {
      await clientRef.current.sendTextTurn(text, { sessionId: activeSessionId, speak: speakReplies });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not send message.");
    }
  };

  const toggleVoiceTalk = async () => {
    const client = clientRef.current;
    const native = getSeraphVoiceNative();
    if (!client) return;
    setError("");

    if (voiceState === "transcribing" || voiceState === "thinking" || voiceState === "speaking") {
      client.bargeIn();
      return;
    }

    if (!native) {
      setError("Native iOS microphone module is unavailable here. Use text input below.");
      return;
    }

    if (voiceState === "listening") {
      try {
        const audioB64 = await native.stopRecording();
        if (audioB64) {
          await client.sendAudioTurn(audioB64, { sessionId: activeSessionId, mimeType: "audio/wav", speak: speakReplies });
        } else {
          client.setListening(false);
        }
      } catch (err) {
        client.setListening(false);
        setError(err instanceof Error ? err.message : "Voice capture failed.");
      }
      return;
    }

    try {
      const perms = await native.requestPermissions();
      if (!perms.microphone) {
        setError("Microphone permission is required to talk to Seraph.");
        return;
      }
      await client.connect();
      await native.startRecording();
      client.setListening(true);
    } catch (err) {
      client.setListening(false);
      setError(err instanceof Error ? err.message : "Could not start recording.");
    }
  };

  const talkButtonTitle = voiceState === "listening"
    ? "Stop & Send"
    : voiceState === "thinking" || voiceState === "speaking"
      ? "Interrupt Seraph"
      : voiceState === "transcribing"
        ? "Transcribing…"
        : "Talk to Seraph";

  return (
    <Page>
      <Heading>Seraph</Heading>
      {!pairing && <NeedsPairing />}
      {error ? <Notice tone="pain" onDismiss={() => setError("")}>{error}</Notice> : null}

      {pairing && (
        <>
          <Card style={{ gap: 12 }}>
            <Label>Voice & Live Chat ({voiceState})</Label>
            <View style={{ flexDirection: "row", gap: 10 }}>
              <View style={{ flex: 1 }}>
                <Button title={talkButtonTitle} onPress={() => void toggleVoiceTalk()} />
              </View>
              <Button
                title={speakReplies ? "Voice On" : "Muted"}
                kind="quiet"
                onPress={() => {
                  if (speakReplies && voiceState !== "listening") clientRef.current?.bargeIn();
                  setSpeakReplies((v) => !v);
                }}
              />
            </View>
            <Input
              value={draft}
              onChangeText={setDraft}
              placeholder="Ask Seraph anything…"
              returnKeyType="send"
              onSubmitEditing={() => void sendTypedTurn()}
            />
            <Button title="Send" kind="quiet" disabled={!draft.trim()} onPress={() => void sendTypedTurn()} />
          </Card>

          {messages.map((item) => (
            <Card key={item.id}>
              <Label>{item.role === "user" ? "You" : "Seraph"}</Label>
              <Body>{item.content}</Body>
            </Card>
          ))}

          {sessions.length > 0 && (
            <>
              <Label>Seraph Threads</Label>
              {sessions.slice(0, 6).map((session) => (
                <Card
                  key={session.id}
                  onPress={() => {
                    if (!pairing) return;
                    setActiveSessionId(session.id);
                    setError("");
                    void loadSeraphSessionMessages(pairing, session.id)
                      .then(setMessages)
                      .catch((err) => setError(err instanceof Error ? err.message : "Could not open thread."));
                  }}
                >
                  <Body>{session.title}</Body>
                </Card>
              ))}
            </>
          )}

          {coachThreads?.pairingId === pairing.pairing_id && coachThreads.list.length > 0 && (
            <>
              <Label>Coach Reflections</Label>
              {coachThreads.list.map((thread) => (
                <Card onPress={() => openCoachThread(undefined, thread.id)} key={thread.id}>
                  <Body>{thread.title}</Body>
                </Card>
              ))}
            </>
          )}
        </>
      )}
    </Page>
  );
}

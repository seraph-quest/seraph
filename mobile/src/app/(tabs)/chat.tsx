import { useFocusEffect } from "expo-router";
import { useCallback, useState } from "react";
import { api, readable } from "../../api";
import { useSettings } from "../../settings";
import { openCoachThread } from "../../start";
import type { ThreadSummary } from "../../contract";
import { Body, Button, Card, Heading, Notice } from "../../components/ui";
import { NeedsPairing, Page } from "../../components/Page";

export default function ChatScreen() {
  const { pairing } = useSettings();
  const [threads, setThreads] = useState<{ pairingId: string; list: ThreadSummary[] } | null>(null);
  const [error, setError] = useState("");
  useFocusEffect(useCallback(() => {
    if (!pairing) return;
    let active = true;
    setError("");
    void api.threads(pairing).then(list => {
      if (active) setThreads({ pairingId: pairing.pairing_id, list });
    }).catch(failure => {
      if (active) { setThreads(null); setError(readable(failure)); }
    });
    return () => { active = false; };
  }, [pairing]));
  return <Page>
    <Heading>Chat</Heading>
    {!pairing && <NeedsPairing />}
    {pairing && <Button title="New conversation" onPress={() => openCoachThread()} />}
    {error && <Notice tone="pain">{error}</Notice>}
    {pairing && threads?.pairingId === pairing.pairing_id && threads.list.map(thread =>
      <Card onPress={() => openCoachThread(undefined, thread.id)} key={thread.id}>
        <Body>{thread.title}</Body>
      </Card>)}
  </Page>;
}

import { useLocalSearchParams } from "expo-router";
import { useEffect, useRef, useState } from "react";
import { ApiError, api, readable } from "../../api";
import { openCoachThread, takeThreadStart, type ThreadStart } from "../../start";
import { newID, useSettings } from "../../settings";
import { cancelTodaysFollowUp } from "../../notifications";
import { Body, Button, Card, Heading, Notice, Tag } from "../../components/ui";
import { Input, NeedsPairing, Page } from "../../components/Page";
import type { CoachProposal } from "../../contract";
import type { CoachMessage } from "../../types";

function parseMessages(raw: string): CoachMessage[] {
  try {
    const items: unknown = JSON.parse(raw);
    if (!Array.isArray(items)) return [];
    return items.flatMap(item => {
      if (!item || (item.role !== "user" && item.role !== "assistant")) return [];
      const text = typeof item.text === "string" ? item.text : Array.isArray(item.parts)
        ? item.parts.filter((part: {type?: string}) => part?.type === "text")
          .map((part: {text?: unknown}) => typeof part.text === "string" ? part.text : "").join("")
        : typeof item.content === "string" ? item.content : "";
      return text ? [{ role: item.role as CoachMessage["role"], text }] : [];
    });
  } catch { return []; }
}

export default function Conversation() {
  const { pairing } = useSettings();
  const { id, fresh } = useLocalSearchParams<{ id: string; fresh?: string }>();
  const [seed, setSeed] = useState<ThreadStart>();
  const [text, setText] = useState("");
  const [messages, setMessages] = useState<CoachMessage[]>([]);
  const [revision, setRevision] = useState<number | null>(null);
  const [proposal, setProposal] = useState<CoachProposal | null>(null);
  const [answered, setAnswered] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [offline, setOffline] = useState("");
  const pending = useRef<{ id: string; text: string; revision: number } | null>(null);
  const generation = useRef(0);

  useEffect(() => {
    const current = ++generation.current;
    if (!id || !pairing) return;
    const start = takeThreadStart(id);
    setSeed(start);
    setText(start?.text ?? "");
    setMessages([]);
    setRevision(null);
    setProposal(null);
    setAnswered(false);
    setBusy(false);
    setError("");
    pending.current = null;
    setOffline("");
    void api.status(pairing).then(status => {
      if (current === generation.current && !status.available) {
        setOffline("Coach conversations are unavailable in Seraph right now. Your journal still works.");
      }
    }).catch(() => {});
    void api.thread(pairing, id).then(({ data, revision }) => {
      if (current === generation.current) { setMessages(parseMessages(data.messages)); setRevision(revision); }
    }).catch(failure => {
      if (current !== generation.current) return;
      if (fresh === "yes" && failure instanceof ApiError && failure.status === 404) setRevision(0);
      else setError(readable(failure));
    });
    return () => { ++generation.current; };
  }, [pairing, id, fresh]);

  async function send() {
    if (!pairing || !id || busy || revision === null || !text.trim() || proposal) return;
    const current = generation.current;
    const value = text.trim();
    const turn = pending.current?.text === value && pending.current.revision === revision
      ? pending.current : { id: newID(), text: value, revision };
    pending.current = turn;
    setBusy(true);
    setError("");
    try {
      const reply = await api.turn(pairing, { thread_id: id, message_id: turn.id, expected_revision: turn.revision, text: turn.text });
      if (current !== generation.current) return;
      pending.current = null;
      setMessages(items => [...items, { role: "user", text: value }, { role: "assistant", text: reply.reply }]);
      setRevision(reply.revision);
      setProposal(reply.proposal ?? null);
      setText("");
    } catch (failure) {
      if (current === generation.current) setError(readable(failure));
    } finally { if (current === generation.current) setBusy(false); }
  }

  async function keep() {
    if (!pairing || !proposal || busy) return;
    const current = generation.current;
    setBusy(true);
    setError("");
    try {
      await api.confirm(pairing, proposal);
      if (current === generation.current) setProposal(null);
    } catch (failure) {
      if (current === generation.current) setError(readable(failure));
    } finally { if (current === generation.current) setBusy(false); }
  }

  async function markAnswered() {
    if (!pairing || !seed?.checkin || busy) return;
    const current = generation.current;
    setBusy(true);
    setError("");
    try {
      const result = await api.markCheckin(pairing, seed.checkin);
      if (current === generation.current) setAnswered(result.answered);
      await cancelTodaysFollowUp(seed.checkin);
    } catch (failure) {
      if (current === generation.current) setError(readable(failure));
    } finally { if (current === generation.current) setBusy(false); }
  }

  return <Page>
    <Heading>Coach</Heading>
    {!pairing && <NeedsPairing />}
    {error && <Notice tone="pain">{error}</Notice>}
    {offline && <Notice>{offline}</Notice>}
    {pairing && <>
      {messages.map((message, index) => <Card key={index}>
        <Tag tone={message.role === "user" ? "muted" : "accent"}>{message.role === "user" ? "You" : "Coach"}</Tag>
        <Body>{message.text}</Body>
      </Card>)}
      {proposal && <Card>
        <Tag>Suggested journal entry</Tag>
        <Body>{proposal.record.title}</Body>
        {Object.entries(proposal.record.data ?? {}).map(([key, value]) => <Body muted key={key}>
          {key.replaceAll("_", " ")}: {typeof value === "string" ? value : JSON.stringify(value)}
        </Body>)}
        <Button title="Confirm this entry" busy={busy} onPress={() => void keep()} />
        <Button kind="quiet" title="Dismiss" disabled={busy} onPress={() => setProposal(null)} />
      </Card>}
      <Input value={text} onChangeText={setText} multiline maxLength={12000}
        accessibilityLabel="Message your coach" placeholder="What would you like to work through?" />
      <Button title="Send" busy={busy} disabled={!text.trim() || revision === null || !!proposal} onPress={() => void send()} />
      {seed?.checkin && <Button title={answered ? "Check-in answered" : "Mark check-in answered"}
        kind="quiet" disabled={answered || busy || messages.length === 0} onPress={() => void markAnswered()} />}
      {revision === null && error && <Button kind="quiet" title="Start a new conversation" onPress={() => openCoachThread()} />}
    </>}
  </Page>;
}

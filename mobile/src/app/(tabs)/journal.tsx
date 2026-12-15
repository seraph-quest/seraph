import { useFocusEffect } from "expo-router";
import { useCallback, useState } from "react";
import { View } from "react-native";
import { api, readable } from "../../api";
import { useSettings } from "../../settings";
import { openCoachThread } from "../../start";
import type { RecordKind, RecordView } from "../../contract";
import { Body, Button, Card, Heading, Notice, Tag } from "../../components/ui";
import { Input, NeedsPairing, Page } from "../../components/Page";

type Filter = RecordKind | "drafts" | undefined;

// Drafts are separate: the kept journal never lists an unconfirmed record.
const kinds: Array<[Filter, string]> = [
  [undefined, "All"], ["drafts", "Drafts"], ["pain", "Pain"], ["issue", "Issues"], ["principle", "Principles"],
  ["decision", "Decisions"], ["self_image", "Self-image"], ["win", "Wins"],
];

export default function JournalScreen() {
  const { pairing } = useSettings();
  const [kind, setKind] = useState<Filter>();
  const [records, setRecords] = useState<{ pairingId: string; list: RecordView[] } | null>(null);
  const [search, setSearch] = useState("");
  const [visibleIDs, setVisibleIDs] = useState<Set<string> | null>(null);
  const [error, setError] = useState("");
  const [version, setVersion] = useState(0);
  const [busy, setBusy] = useState<string | null>(null);

  useFocusEffect(useCallback(() => {
    if (!pairing) return;
    let active = true;
    setError("");
    setVisibleIDs(null);
    void (kind === "drafts" ? api.records(pairing, undefined, true) : api.records(pairing, kind)).then(list => {
      if (active) setRecords({ pairingId: pairing.pairing_id, list });
    }).catch(failure => {
      if (active) { setRecords(null); setError(readable(failure)); }
    });
    return () => { active = false; };
  }, [pairing, kind, version]));

  async function run(key: string, work: () => Promise<void>) {
    if (busy) return;
    setBusy(key);
    setError("");
    try { await work(); } catch (failure) { setError(readable(failure)); }
    finally { setBusy(null); }
  }

  return <Page>
    <Heading>Journal</Heading>
    {!pairing && <NeedsPairing />}
    {error && <Notice tone="pain">{error}</Notice>}
    {pairing && <>
      <Input placeholder="Search your journal" accessibilityLabel="Search your journal" value={search} onChangeText={text => {
        setSearch(text); if (!text.trim()) setVisibleIDs(null);
      }} onSubmitEditing={() => {
        if (search.trim()) void run("search", async () =>
          setVisibleIDs(new Set((await api.search(pairing, search.trim())).map(item => item.id))));
      }} returnKeyType="search" />
      <View style={{ flexDirection: "row", flexWrap: "wrap", gap: 6 }}>
        {kinds.map(([id, label]) => <Button title={label} key={label} kind={id === kind ? "primary" : "quiet"}
          onPress={() => { setKind(id); setSearch(""); }} />)}
      </View>
      {records?.pairingId === pairing.pairing_id && records.list.filter(
        ({ record }) => !visibleIDs || visibleIDs.has(record.id),
      ).map(({ record, revision }) => <Card key={record.id}>
        <Body>{record.title}</Body>
        {!record.confirmed && <>
          <Tag>Draft</Tag>
          <View style={{ flexDirection: "row", gap: 8 }}>
            <Button title="Keep" busy={busy === record.id} onPress={() => void run(record.id, async () => {
                await api.keep(pairing, record.id, revision);
                setVersion(current => current + 1);
              })} />
            <Button title="Discard" kind="quiet" onPress={() => void run(record.id, async () => {
              await api.discard(pairing, record.id);
              setVersion(current => current + 1);
            })} />
          </View>
        </>}
        <Button kind="quiet" title={record.thread_id ? "Continue conversation" : "Talk about this record"}
          onPress={() => openCoachThread(
            record.thread_id ? undefined : { text: `Help me reflect on my ${record.type.replaceAll("_", " ")}: ${record.title}` },
            record.thread_id ?? undefined,
          )} />
      </Card>)}
      {records?.pairingId === pairing.pairing_id && records.list.length === 0 && <Body muted>{kind === "drafts" ? "No drafts." : "No records yet."}</Body>}
    </>}
  </Page>;
}

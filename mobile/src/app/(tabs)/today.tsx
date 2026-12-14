import { useFocusEffect } from "expo-router";
import { useCallback, useState } from "react";
import { View } from "react-native";
import { api, readable } from "../../api";
import { EXERCISES, MARKABLE } from "../../exercises";
import { overview, shiftDay, startExercise } from "../../overview";
import { dayKey } from "../../settingsModel";
import { useSettings } from "../../settings";
import { openCoachThread } from "../../start";
import type { MorningFocus } from "../../contract";
import type { CheckinKind, Overview } from "../../types";
import { Body, Button, Card, Heading, Label, Notice } from "../../components/ui";
import { Grid } from "../../components/Grid";
import { NeedsPairing, Page } from "../../components/Page";

export default function TodayScreen() {
  const { pairing } = useSettings();
  const [result, setResult] = useState<{
    pairingId: string; data: Overview; answered: Record<CheckinKind, boolean>; focus: MorningFocus | null;
  } | null>(null);
  const [version, setVersion] = useState(0);
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState("");
  const current = pairing && pairing.pairing_id === result?.pairingId ? result : null;

  useFocusEffect(useCallback(() => {
    if (!pairing) return;
    let active = true;
    const now = new Date(), today = dayKey(now);
    setError("");
    void Promise.all([
      api.rhythm(pairing), api.records(pairing),
      api.activity(pairing, shiftDay(today, -21), today),
      api.checkin(pairing, "morning"), api.checkin(pairing, "evening"), api.focus(pairing),
    ]).then(([rhythm, records, activity, morning, evening, focus]) => {
      if (active) setResult({
        pairingId: pairing.pairing_id,
        data: overview(now, activity, rhythm, records),
        answered: { morning: morning.answered, evening: evening.answered },
        focus,
      });
    }).catch(failure => {
      if (active) { setResult(null); setError(readable(failure)); }
    });
    return () => { active = false; };
  }, [pairing, version]));

  async function mark(exercise: string) {
    if (!pairing || pending) return;
    setError("");
    setPending(exercise);
    try {
      await api.markExercise(pairing, exercise);
      setVersion(current => current + 1);
    } catch (failure) { setError(readable(failure)); }
    finally { setPending(null); }
  }

  return <Page>
    <Heading>Today</Heading>
    {!pairing && <NeedsPairing />}
    {error && <Notice tone="pain">{error}</Notice>}
    {pairing && !error && <>
      <Card>
        <Label>Check-ins</Label>
        {current?.focus && <Body muted size={14}>
          {current.focus.kind === "principle" ? "Today's principle" : "Today's self-image"}: {current.focus.title}
        </Body>}
        {(["morning", "evening"] as const).map(kind => <Button
          key={kind}
          kind="quiet"
          title={`${kind === "morning" ? "Morning" : "Evening"} check-in${current?.answered[kind] ? " · done" : ""}`}
          onPress={() => openCoachThread({ text: `${kind === "morning" ? "Morning" : "Evening"} check-in.`, checkin: kind })}
        />)}
      </Card>
      {current ? <Grid data={current.data} onStart={step => openCoachThread({ text: step.prompt }, step.threadId)}
        onAsk={() => openCoachThread({ text: "Where am I?" })} /> : <Body muted>Loading your progress…</Body>}
      {current && <View style={{ gap: 12 }}>
        <Heading size={22}>Exercises</Heading>
        {EXERCISES.map(exercise => <Card key={exercise.id}>
          <Heading size={18}>{exercise.label}</Heading>
          <Body muted size={14}>{exercise.purpose}</Body>
          <Button kind="quiet" title="Start" onPress={() => openCoachThread({ text: startExercise(exercise).prompt })} />
          {MARKABLE.includes(exercise.id) && <Button kind="quiet" title="I did it" busy={pending === exercise.id}
            disabled={pending !== null && pending !== exercise.id} onPress={() => void mark(exercise.id)} />}
        </Card>)}
      </View>}
    </>}
    {pairing && error && <Button kind="quiet" title="Reload" onPress={() => setVersion(current => current + 1)} />}
  </Page>;
}

import { useState } from "react";
import { Switch, View } from "react-native";
import { api } from "../../api";
import { parsePairing } from "../../connection";
import { useSettings } from "../../settings";
import { fmtTime, parseTime, type TimeOfDay } from "../../settingsModel";
import { Body, Button, Card, Heading, Label, Notice } from "../../components/ui";
import { Input, Page } from "../../components/Page";

function TimeField({ label, value, onSet }: { label: string; value: TimeOfDay; onSet: (value: TimeOfDay) => void }) {
  const [text, setText] = useState(fmtTime(value));
  return <View style={{ gap: 6 }}>
    <Label>{label}</Label>
    <Input value={text} onChangeText={setText} keyboardType="numbers-and-punctuation" accessibilityLabel={label}
      onEndEditing={() => {
        const parsed = parseTime(text);
        if (parsed) onSet(parsed);
        setText(fmtTime(parsed ?? value));
      }} />
  </View>;
}

export default function SettingsScreen() {
  const { pairing, settings, update, loaded, link, unlink } = useSettings();
  const [code, setCode] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function connect() {
    setError("");
    setBusy(true);
    try {
      const proposed = parsePairing(code);
      await api.records(proposed);
      link(code);
      setCode("");
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not pair this iPhone.");
    } finally { setBusy(false); }
  }

  return <Page>
    <Heading>Settings</Heading>
    <Card>
      <Label>Seraph connection</Label>
      {pairing ? <>
        <Body>{pairing.origin}</Body>
        <Button kind="quiet" title="Forget pairing on this iPhone" onPress={() => {
          try { unlink(); } catch { setError("Could not remove the pairing from this iPhone."); }
        }} />
        <Body size={13} muted>Revoke access from Seraph Settings if this iPhone is lost.</Body>
      </> : <>
        <Body muted>Open Seraph Settings, create a Coach phone pairing, then paste the code here.</Body>
        <Input accessibilityLabel="Pairing code" placeholder="Pairing code" value={code}
          autoCorrect={false} autoCapitalize="none" secureTextEntry onChangeText={setCode} />
        <Button title="Pair iPhone" busy={busy} disabled={!loaded || !code.trim()} onPress={() => void connect()} />
      </>}
      {error && <Notice tone="pain">{error}</Notice>}
    </Card>
    {loaded && <Card>
      <Label>Local reminders</Label>
      <TimeField label="Morning" value={settings.morning} onSet={morning => update({ morning })} />
      <TimeField label="Evening" value={settings.evening} onSet={evening => update({ evening })} />
      <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between" }}>
        <Body>Follow up once</Body>
        <Switch accessibilityLabel="Follow up once" value={settings.followUp} onValueChange={followUp => update({ followUp })} />
      </View>
      <View style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between" }}>
        <Body>Midday nudge</Body>
        <Switch accessibilityLabel="Midday nudge" value={settings.midday} onValueChange={midday => update({ midday })} />
      </View>
      <Body muted size={13}>Reminders are scheduled on this iPhone.</Body>
    </Card>}
  </Page>;
}

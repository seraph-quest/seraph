import { ScrollView, TextInput, type TextInputProps } from "react-native";
import { router } from "expo-router";
import type { ReactNode } from "react";
import { useColors } from "../theme";
import { useSettings } from "../settings";
import { Body, Button, Card } from "./ui";

export function Page({ children }: { children: ReactNode }) {
  const colors = useColors();
  return <ScrollView
    keyboardShouldPersistTaps="handled"
    contentInsetAdjustmentBehavior="automatic"
    style={{ backgroundColor: colors.paper }}
    contentContainerStyle={{ padding: 18, gap: 16 }}
  >{children}</ScrollView>;
}

export function Input(props: TextInputProps) {
  const colors = useColors();
  return <TextInput
    placeholderTextColor={colors.muted}
    style={{ color: colors.ink, backgroundColor: colors.card, borderColor: colors.line,
      borderWidth: 1, borderRadius: 12, padding: 12, minHeight: 44, fontSize: 16 }}
    {...props}
  />;
}

export function NeedsPairing() {
  const { loaded } = useSettings();
  return <Card>
    <Body muted>{loaded ? "Pair this iPhone to use Coach." : "Opening Coach…"}</Body>
    {loaded && <Button title="Open Settings" onPress={() => router.navigate("/settings")} />}
  </Card>;
}

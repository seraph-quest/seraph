import type { ReactNode } from "react";
import { ActivityIndicator, Pressable, StyleSheet, Text, View, type StyleProp, type TextStyle, type ViewStyle } from "react-native";
import { serif, useColors } from "../theme";

export function Heading({ children, size = 28, style }: { children: ReactNode; size?: number; style?: StyleProp<TextStyle> }) {
  const c = useColors();
  return <Text style={[{ fontFamily: serif, fontSize: size, color: c.ink, fontWeight: "500", letterSpacing: -0.3 }, style]}>{children}</Text>;
}

export function Body({
  children,
  muted,
  size = 16,
  style,
  numberOfLines,
}: {
  children: ReactNode;
  muted?: boolean;
  size?: number;
  style?: StyleProp<TextStyle>;
  numberOfLines?: number;
}) {
  const c = useColors();
  return <Text numberOfLines={numberOfLines} style={[{ fontSize: size, lineHeight: size * 1.45, color: muted ? c.muted : c.ink }, style]}>{children}</Text>;
}

export function Label({ children }: { children: ReactNode }) {
  const c = useColors();
  return <Text style={{ fontSize: 13, fontWeight: "500", color: c.muted, marginBottom: 8, marginLeft: 2 }}>{children}</Text>;
}

export function Card({ children, style, onPress }: { children: ReactNode; style?: StyleProp<ViewStyle>; onPress?: () => void }) {
  const c = useColors();
  const box = [styles.card, { backgroundColor: c.card, borderColor: c.line }, style];
  if (!onPress) return <View style={box}>{children}</View>;
  return (
    <Pressable onPress={onPress} style={({ pressed }) => [box, pressed && { opacity: 0.7 }]}>
      {children}
    </Pressable>
  );
}

export function Button({
  title,
  onPress,
  kind = "primary",
  busy,
  disabled,
}: {
  title: string;
  onPress: () => void;
  kind?: "primary" | "quiet";
  busy?: boolean;
  disabled?: boolean;
}) {
  const c = useColors();
  const primary = kind === "primary";
  return (
    <Pressable
      accessibilityRole="button"
      disabled={disabled || busy}
      onPress={onPress}
      style={({ pressed }) => [
        styles.button,
        primary ? { backgroundColor: c.accent } : { backgroundColor: "transparent", borderColor: c.lineStrong, borderWidth: StyleSheet.hairlineWidth },
        (pressed || disabled) && { opacity: 0.6 },
      ]}
    >
      {busy ? <ActivityIndicator color={primary ? c.inverse : c.ink} /> : <Text style={{ color: primary ? c.inverse : c.ink, fontSize: 15, fontWeight: "600" }}>{title}</Text>}
    </Pressable>
  );
}

/** A gentle line: errors, "nothing caught", "saved for later". */
export function Notice({ children, tone = "muted", onDismiss }: { children: ReactNode; tone?: "muted" | "pain"; onDismiss?: () => void }) {
  const c = useColors();
  return (
    <Pressable onPress={onDismiss} style={[styles.notice, { backgroundColor: tone === "pain" ? c.painSoft : c.ground }]}>
      <Text style={{ color: tone === "pain" ? c.pain : c.muted, fontSize: 14.5, lineHeight: 20 }}>{children}</Text>
    </Pressable>
  );
}

export function Tag({ children, tone = "accent" }: { children: ReactNode; tone?: "accent" | "muted" }) {
  const c = useColors();
  return (
    <View style={{ alignSelf: "flex-start", borderRadius: 999, paddingHorizontal: 8, paddingVertical: 2, backgroundColor: tone === "accent" ? c.accentSoft : c.ground }}>
      <Text style={{ fontSize: 12, fontWeight: "500", color: tone === "accent" ? c.accentInk : c.muted }}>{children}</Text>
    </View>
  );
}

const styles = StyleSheet.create({
  card: { borderRadius: 16, borderWidth: StyleSheet.hairlineWidth, padding: 16, gap: 8 },
  button: { borderRadius: 999, paddingHorizontal: 18, paddingVertical: 11, alignItems: "center", justifyContent: "center", minHeight: 44 },
  notice: { borderRadius: 12, paddingHorizontal: 14, paddingVertical: 10 },
});

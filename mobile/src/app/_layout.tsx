import { useLastNotificationResponse } from "expo-notifications";
import { DarkTheme, DefaultTheme, router, Stack, ThemeProvider } from "expo-router";
import { useEffect, useRef } from "react";
import { AppState, useColorScheme } from "react-native";
import { ApiError, api } from "../api";
import { cancelPhoneReminders, scheduleCheckins, setForegroundHandler } from "../notifications";
import { SettingsProvider, useSettings } from "../settings";
import { serif, useColors } from "../theme";

setForegroundHandler();

function PhoneReminders() {
  const { settings, pairing, loaded } = useSettings();
  const response = useLastNotificationResponse();
  const handled = useRef<string | null>(null);

  useEffect(() => {
    if (!response) return;
    const key = `${response.notification.request.identifier}:${response.notification.date}`;
    if (handled.current === key) return;
    handled.current = key;
    router.navigate("/today");
  }, [response]);

  useEffect(() => {
    if (!loaded) return;
    if (!pairing) {
      void cancelPhoneReminders().catch(() => {});
      return;
    }
    let active = true;
    async function refresh() {
      if (!pairing) return;
      const [morning, evening] = await Promise.allSettled([
        api.checkin(pairing, "morning"), api.checkin(pairing, "evening"),
      ]);
      if (!active) return;
      if ([morning, evening].some(result => result.status === "rejected" &&
        result.reason instanceof ApiError && result.reason.status === 401)) {
        await cancelPhoneReminders();
        return;
      }
      const done = {
        morning: morning.status === "fulfilled" && morning.value.answered,
        evening: evening.status === "fulfilled" && evening.value.answered,
      };
      const waiting = [morning, evening].filter(result => result.status === "fulfilled" && !result.value.answered).length;
      await scheduleCheckins(settings, { done, waiting });
    }
    void refresh().catch(() => {});
    const listener = AppState.addEventListener("change", (status) => {
      if (status === "active") void refresh().catch(() => {});
    });
    return () => { active = false; listener.remove(); };
  }, [loaded, pairing, settings]);
  return null;
}

function Navigator() {
  const colors = useColors();
  const scheme = useColorScheme();
  const base = scheme === "dark" ? DarkTheme : DefaultTheme;
  return <ThemeProvider value={{
    ...base, colors: { ...base.colors, background: colors.paper, card: colors.paper,
      text: colors.ink, primary: colors.accent, border: colors.line },
  }}>
    <Stack screenOptions={{
      contentStyle: { backgroundColor: colors.paper },
      headerStyle: { backgroundColor: colors.paper },
      headerTintColor: colors.accent,
      headerTitleStyle: { fontFamily: serif, color: colors.ink },
      headerShadowVisible: false,
    }}>
      <Stack.Screen name="index" options={{ headerShown: false }} />
      <Stack.Screen name="(tabs)" options={{ headerShown: false }} />
      <Stack.Screen name="c/[id]" options={{ title: "Conversation", headerBackTitle: "Back" }} />
    </Stack>
    <PhoneReminders />
  </ThemeProvider>;
}

export default function RootLayout() {
  return <SettingsProvider><Navigator /></SettingsProvider>;
}

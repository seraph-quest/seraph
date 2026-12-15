import { Platform, useColorScheme } from "react-native";

/** The web app's paper palette (src/app/globals.css), light and dark. One accent. */
const light = {
  paper: "#fbfaf8",
  ground: "#f3f1ed",
  card: "#ffffff",
  bubble: "#f0eee9",
  ink: "#1c1b19",
  muted: "#6b675f",
  faint: "#a39e95",
  line: "#e9e6e0",
  lineStrong: "#d8d4cc",
  inverse: "#ffffff",
  accent: "#3554d1",
  accentInk: "#2c46b0",
  accentSoft: "#edf0fd",
  pain: "#c2531a",
  painSoft: "#fcefe6",
  ok: "#1d7549",
  due: "#e08a1e",
  miss: "#c93a32",
};

const dark: typeof light = {
  paper: "#161615",
  ground: "#101010",
  card: "#1e1e1c",
  bubble: "#2a2a27",
  ink: "#edebe6",
  muted: "#a5a199",
  faint: "#6e6a63",
  line: "#2a2927",
  lineStrong: "#3b3936",
  inverse: "#161615",
  accent: "#8ea2ff",
  accentInk: "#aab9ff",
  accentSoft: "#1f2440",
  pain: "#ee8a4e",
  painSoft: "#33200f",
  ok: "#62c391",
  due: "#e9a13f",
  miss: "#ec6a60",
};

export type Palette = typeof light;

export function useColors(): Palette {
  return useColorScheme() === "dark" ? dark : light;
}

/** New York on iOS (the web's ui-serif), a plain serif elsewhere. */
export const serif = Platform.select({ ios: "New York", default: "serif" });

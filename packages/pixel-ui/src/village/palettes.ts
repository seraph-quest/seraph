import { ThemeMode } from "../types";
import { VillageTimeOfDay, type VillagePalette } from "./types";

function makePalette(
  timeOfDay: VillageTimeOfDay,
  slots: Omit<VillagePalette, "timeOfDay" | "colors">,
): VillagePalette {
  const unique = Array.from(new Set(Object.values(slots).map((c) => c.toLowerCase())));
  return {
    timeOfDay,
    ...slots,
    colors: unique,
  };
}

export const VILLAGE_PALETTES: Readonly<Record<VillageTimeOfDay, VillagePalette>> = {
  [VillageTimeOfDay.Day]: makePalette(VillageTimeOfDay.Day, {
    outline: "#34221a",
    grassBase: "#68b852",
    grassLight: "#8ed464",
    grassDark: "#499442",
    flowerA: "#fff6d6",
    flowerB: "#ff8ba0",
    pathBase: "#e2bf85",
    pathEdge: "#c49658",
    pathHi: "#f3dca8",
    cobbleBase: "#c9c0b1",
    cobbleLight: "#fbf0d7",
    cobbleDark: "#8f8578",
    waterDeep: "#2579b8",
    waterMid: "#3da6dc",
    waterFoam: "#b8f1ff",
    woodDark: "#5c3420",
    woodMid: "#8f5634",
    woodLight: "#bf8150",
    leafDark: "#246e41",
    leafMid: "#3b994e",
    leafLight: "#76d160",
    wallBase: "#fbf0d7",
    wallShade: "#dfd0b0",
    roofLib: "#325c9e",
    roofLibHi: "#5c92db",
    roofForge: "#b5492e",
    roofForgeHi: "#e87846",
    windowGlow: "#8be8ff",
    accentGold: "#ffd24a",
    robeDark: "#203d7d",
    robeMid: "#3868bf",
    robeLight: "#79b8ff",
    eyeGlow: "#72f25e",
  }),

  [VillageTimeOfDay.Dawn]: makePalette(VillageTimeOfDay.Dawn, {
    outline: "#3a252e",
    grassBase: "#66ad62",
    grassLight: "#98cc76",
    grassDark: "#498752",
    flowerA: "#ffe9d2",
    flowerB: "#ff99b2",
    pathBase: "#e3b68c",
    pathEdge: "#bd8968",
    pathHi: "#f6d4af",
    cobbleBase: "#cbbcb8",
    cobbleLight: "#ffeede",
    cobbleDark: "#8e7f84",
    waterDeep: "#3b6fa8",
    waterMid: "#629fd1",
    waterFoam: "#ffd9e8",
    woodDark: "#5b3230",
    woodMid: "#8c5145",
    woodLight: "#c47d64",
    leafDark: "#2f6b4b",
    leafMid: "#4d915c",
    leafLight: "#96c970",
    wallBase: "#ffeede",
    wallShade: "#e3c5b8",
    roofLib: "#4d529e",
    roofLibHi: "#8483d9",
    roofForge: "#ba5342",
    roofForgeHi: "#f28e63",
    windowGlow: "#ffd884",
    accentGold: "#ffdc6b",
    robeDark: "#2b3d80",
    robeMid: "#4b6fc4",
    robeLight: "#90c1ff",
    eyeGlow: "#85ff6e",
  }),

  [VillageTimeOfDay.Dusk]: makePalette(VillageTimeOfDay.Dusk, {
    outline: "#2b1c2e",
    grassBase: "#4f8b55",
    grassLight: "#74ad60",
    grassDark: "#386845",
    flowerA: "#ffe2b8",
    flowerB: "#f27d9b",
    pathBase: "#c9966e",
    pathEdge: "#9c6b4d",
    pathHi: "#e0b384",
    cobbleBase: "#a8979c",
    cobbleLight: "#f2dac4",
    cobbleDark: "#6e616e",
    waterDeep: "#2b4f82",
    waterMid: "#4979b0",
    waterFoam: "#f5c4a6",
    woodDark: "#4a2826",
    woodMid: "#78443a",
    woodLight: "#ad6c52",
    leafDark: "#214f42",
    leafMid: "#36734e",
    leafLight: "#76a65d",
    wallBase: "#f2dac4",
    wallShade: "#cca693",
    roofLib: "#464285",
    roofLibHi: "#7a6cc2",
    roofForge: "#9e4135",
    roofForgeHi: "#e67345",
    windowGlow: "#ffc44f",
    accentGold: "#ffcf54",
    robeDark: "#26336e",
    robeMid: "#4262b0",
    robeLight: "#82b4f5",
    eyeGlow: "#7df566",
  }),

  [VillageTimeOfDay.Starlight]: makePalette(VillageTimeOfDay.Starlight, {
    outline: "#17142b",
    grassBase: "#2b6357",
    grassLight: "#438a72",
    grassDark: "#1d4745",
    flowerA: "#e6f5ff",
    flowerB: "#c89eff",
    pathBase: "#6e6478",
    pathEdge: "#4e465c",
    pathHi: "#94889e",
    cobbleBase: "#666785",
    cobbleLight: "#d6d4ea",
    cobbleDark: "#42435e",
    waterDeep: "#1c2c5e",
    waterMid: "#2f5394",
    waterFoam: "#88c9ff",
    woodDark: "#382530",
    woodMid: "#5c3b40",
    woodLight: "#855956",
    leafDark: "#1a3f4a",
    leafMid: "#28615d",
    leafLight: "#4c9178",
    wallBase: "#d6d4ea",
    wallShade: "#9e9cb8",
    roofLib: "#323478",
    roofLibHi: "#6168bd",
    roofForge: "#783a46",
    roofForgeHi: "#bf614f",
    windowGlow: "#ffd45e",
    accentGold: "#ffe066",
    robeDark: "#22347a",
    robeMid: "#4273cc",
    robeLight: "#9ad1ff",
    eyeGlow: "#8fff78",
  }),
};

export function resolveVillageTimeOfDay(
  theme: ThemeMode,
  hour: number,
  prefersDark = false,
  override?: VillageTimeOfDay,
): VillageTimeOfDay {
  if (override) {
    return override;
  }
  const normalizedHour = ((Math.floor(hour) % 24) + 24) % 24;
  if (theme === ThemeMode.Paper) {
    if (normalizedHour >= 5 && normalizedHour < 9) {
      return VillageTimeOfDay.Dawn;
    }
    if (normalizedHour >= 17 && normalizedHour < 21) {
      return VillageTimeOfDay.Dusk;
    }
    return VillageTimeOfDay.Day;
  }
  if (theme === ThemeMode.Night) {
    return VillageTimeOfDay.Starlight;
  }
  if (prefersDark) {
    return VillageTimeOfDay.Starlight;
  }
  if (normalizedHour >= 5 && normalizedHour < 9) {
    return VillageTimeOfDay.Dawn;
  }
  if (normalizedHour >= 9 && normalizedHour < 17) {
    return VillageTimeOfDay.Day;
  }
  if (normalizedHour >= 17 && normalizedHour < 21) {
    return VillageTimeOfDay.Dusk;
  }
  return VillageTimeOfDay.Starlight;
}

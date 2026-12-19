import { RpgView } from "../types";
import {
  VILLAGE_COLS,
  VILLAGE_ROWS,
  VillageLandmarkId,
  VillageTileKind,
  type VillageLandmark,
  type VillagePoint,
} from "./types";

const G = VillageTileKind.Grass;
const GF = VillageTileKind.GrassFlower;
const P = VillageTileKind.Path;
const C = VillageTileKind.Cobble;
const W = VillageTileKind.Water;
const BR = VillageTileKind.Bridge;
const T = VillageTileKind.Tree;
const B = VillageTileKind.Building;
const O = VillageTileKind.Fountain;
const H = VillageTileKind.Hearth;

/** Exact 16×9 Fantasy D GBA village tilemap (256×144 logical pixels, locked to 672×378 backdrop). */
export const VILLAGE_MAP: ReadonlyArray<ReadonlyArray<VillageTileKind>> = [
  // 0   1   2   3   4   5   6   7   8   9  10  11  12  13  14  15
  [T, T, T, T, T, T, T, T, T, T, T, T, T, T, T, T], // 0
  [T, T, B, B, B, B, B, P, P, T, T, B, B, B, T, T], // 1
  [T, GF, B, B, B, B, B, P, P, GF, GF, B, B, B, G, T], // 2
  [T, GF, B, B, B, GF, C, C, C, C, G, B, B, B, G, T], // 3
  [T, P, P, P, P, P, C, O, O, C, P, P, P, G, G, T], // 4
  [T, G, G, G, G, G, C, O, O, C, G, G, P, GF, GF, T], // 5
  [T, G, G, H, H, GF, GF, C, C, G, G, G, P, G, G, T], // 6
  [T, T, G, H, H, G, G, P, P, G, W, W, BR, W, W, W], // 7
  [T, T, T, T, T, T, T, P, P, G, W, G, P, GF, T, T], // 8
];

const WALKABLE_TILES = new Set<VillageTileKind>([
  VillageTileKind.Grass,
  VillageTileKind.GrassFlower,
  VillageTileKind.GrassLush,
  VillageTileKind.Path,
  VillageTileKind.Cobble,
  VillageTileKind.Bridge,
]);

export function getTileAt(col: number, row: number): VillageTileKind | null {
  if (
    !Number.isInteger(col)
    || !Number.isInteger(row)
    || col < 0
    || row < 0
    || col >= VILLAGE_COLS
    || row >= VILLAGE_ROWS
  ) {
    return null;
  }
  return VILLAGE_MAP[row][col];
}

export function isTileWalkable(col: number, row: number): boolean {
  const tile = getTileAt(col, row);
  return tile !== null && WALKABLE_TILES.has(tile);
}

export const VILLAGE_LANDMARKS: ReadonlyArray<VillageLandmark> = [
  {
    id: VillageLandmarkId.ArcaneLibrary,
    label: "Arcane Library",
    hint: "Open Memory",
    bounds: { col: 1.8, row: 0.6, w: 2.9, h: 3.1 },
    approach: { col: 2, row: 4 },
    targetView: RpgView.Codex,
  },
  {
    id: VillageLandmarkId.GuildBoard,
    label: "Guild Board",
    hint: "Open Quest Log",
    bounds: { col: 5.3, row: 1.0, w: 1.9, h: 1.8 },
    approach: { col: 6, row: 3 },
    targetView: RpgView.QuestLog,
  },
  {
    id: VillageLandmarkId.ForgeArmory,
    label: "Forge & Armory",
    hint: "Open Armory",
    bounds: { col: 10.6, row: 0.4, w: 3.5, h: 3.3 },
    approach: { col: 11, row: 4 },
    targetView: RpgView.Armory,
  },
  {
    id: VillageLandmarkId.SanctumFountain,
    label: "Sanctum Fountain",
    hint: "Talk to Seraph",
    bounds: { col: 7.0, row: 3.6, w: 2.0, h: 1.8 },
    approach: { col: 6, row: 5 },
    targetView: RpgView.Sanctum,
  },
  {
    id: VillageLandmarkId.CampfireHearth,
    label: "Coach Hearth",
    hint: "Check-Ins & Rhythm",
    bounds: { col: 3.0, row: 5.8, w: 2.0, h: 1.8 },
    approach: { col: 5, row: 6 },
    targetView: RpgView.QuestLog,
  },
];

export function getLandmarkById(id: VillageLandmarkId): VillageLandmark {
  const found = VILLAGE_LANDMARKS.find((lm) => lm.id === id);
  return (
    found
    ?? VILLAGE_LANDMARKS.find((lm) => lm.id === VillageLandmarkId.SanctumFountain)
    ?? VILLAGE_LANDMARKS[0]
  );
}

export function samePoint(a: VillagePoint, b: VillagePoint): boolean {
  return a.col === b.col && a.row === b.row;
}

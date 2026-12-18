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
const GL = VillageTileKind.GrassLush;
const P = VillageTileKind.Path;
const C = VillageTileKind.Cobble;
const W = VillageTileKind.Water;
const BR = VillageTileKind.Bridge;
const T = VillageTileKind.Tree;
const PN = VillageTileKind.Pine;
const F = VillageTileKind.Fence;
const B = VillageTileKind.Building;
const O = VillageTileKind.Fountain;
const H = VillageTileKind.Hearth;

/** Exact 16×10 GBA village tilemap (256×160 logical pixels). */
export const VILLAGE_MAP: ReadonlyArray<ReadonlyArray<VillageTileKind>> = [
  // 0   1   2   3   4   5   6   7   8   9  10  11  12  13  14  15
  [T, B, B, B, B, F, T, F, PN, F, T, B, B, B, B, T], // 0
  [T, B, B, B, B, GF, B, B, B, B, GF, B, B, B, B, T], // 1
  [T, B, B, B, B, GL, B, B, B, B, GL, B, B, B, B, T], // 2
  [PN, GL, P, P, GL, P, P, P, P, P, P, GL, P, P, GL, PN], // 3
  [T, GF, P, GL, G, G, C, C, C, C, G, G, P, GF, G, T], // 4
  [T, G, P, G, G, C, C, O, O, C, C, G, P, GL, G, T], // 5
  [PN, G, P, P, P, P, C, C, C, C, P, P, P, GF, G, T], // 6
  [T, GF, H, H, P, P, GF, G, G, GF, W, W, BR, W, W, W], // 7
  [T, GL, H, H, P, GF, G, G, GF, G, W, GF, P, G, GL, T], // 8
  [T, PN, G, F, F, G, PN, T, G, W, W, G, GF, PN, T, T], // 9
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
    bounds: { col: 1, row: 0, w: 4, h: 3 },
    approach: { col: 2, row: 3 },
    targetView: RpgView.Codex,
  },
  {
    id: VillageLandmarkId.GuildBoard,
    label: "Guild Board",
    hint: "Open Quest Log",
    bounds: { col: 6, row: 1, w: 4, h: 2 },
    approach: { col: 7, row: 3 },
    targetView: RpgView.QuestLog,
  },
  {
    id: VillageLandmarkId.ForgeArmory,
    label: "Forge & Armory",
    hint: "Open Armory",
    bounds: { col: 11, row: 0, w: 4, h: 3 },
    approach: { col: 12, row: 3 },
    targetView: RpgView.Armory,
  },
  {
    id: VillageLandmarkId.SanctumFountain,
    label: "Sanctum Fountain",
    hint: "Talk to Seraph",
    bounds: { col: 7, row: 5, w: 2, h: 1 },
    approach: { col: 6, row: 5 },
    targetView: RpgView.Sanctum,
  },
  {
    id: VillageLandmarkId.CampfireHearth,
    label: "Coach Hearth",
    hint: "Check-Ins & Rhythm",
    bounds: { col: 2, row: 7, w: 2, h: 2 },
    approach: { col: 4, row: 7 },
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

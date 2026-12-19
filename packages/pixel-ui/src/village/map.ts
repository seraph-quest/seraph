import { RpgView } from "../types";
import {
  VILLAGE_COLS,
  VILLAGE_ROWS,
  VillageLandmarkId,
  VillageTileKind,
  type VillageFxAnchors,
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

/** Exact 16×9 Option D2 expanded Fantasy D glade tilemap (256×144 logical, locked to 672×378 backdrop). */
export const VILLAGE_MAP: ReadonlyArray<ReadonlyArray<VillageTileKind>> = [
  // 0   1   2   3   4   5   6   7   8   9  10  11  12  13  14  15
  [T, T, T, T, T, T, T, P, P, T, T, T, T, T, T, T], // 0
  [T, B, B, T, T, T, T, P, P, T, B, B, T, T, B, T], // 1
  [T, B, B, G, B, B, B, P, P, B, B, B, B, G, G, T], // 2
  [T, B, B, G, B, B, G, C, C, B, B, B, B, GF, GF, T], // 3
  [P, P, P, P, P, P, C, O, O, C, P, P, G, G, G, T], // 4
  [G, G, G, G, GF, GF, C, O, O, C, P, P, G, T, T, T], // 5
  [T, T, G, G, H, H, GF, C, C, G, W, BR, W, W, W, W], // 6
  [T, T, G, G, H, H, G, P, P, W, W, BR, W, W, W, W], // 7
  [T, T, T, T, T, T, G, P, P, W, G, P, T, G, G, T], // 8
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
    bounds: { col: 3.5, row: 1.6, w: 2.3, h: 2.5 },
    approach: { col: 4, row: 4 },
    targetView: RpgView.Codex,
  },
  {
    id: VillageLandmarkId.GuildBoard,
    label: "Guild Board",
    hint: "Open Quest Log",
    bounds: { col: 6.0, row: 2.0, w: 1.5, h: 1.5 },
    approach: { col: 7, row: 3 },
    targetView: RpgView.QuestLog,
  },
  {
    id: VillageLandmarkId.ForgeArmory,
    label: "Forge & Armory",
    hint: "Open Armory",
    bounds: { col: 9.7, row: 1.5, w: 2.8, h: 2.7 },
    approach: { col: 10, row: 4 },
    targetView: RpgView.Armory,
  },
  {
    id: VillageLandmarkId.SanctumFountain,
    label: "Sanctum Fountain",
    hint: "Talk to Seraph",
    bounds: { col: 7.0, row: 3.7, w: 2.0, h: 1.9 },
    approach: { col: 6, row: 5 },
    targetView: RpgView.Sanctum,
  },
  {
    id: VillageLandmarkId.CampfireHearth,
    label: "Coach Hearth",
    hint: "Check-Ins & Rhythm",
    bounds: { col: 4.0, row: 5.5, w: 2.4, h: 2.0 },
    approach: { col: 6, row: 6 },
    targetView: RpgView.QuestLog,
  },
];

/** Data-driven FX anchor coordinates locked to Option D2 (256×144 logical pixels). */
export const VILLAGE_FX_ANCHORS: VillageFxAnchors = {
  fountain: { cx: 128, cy: 73 },
  campfire: { cx: 84, cy: 96 },
  forgeChimney: { x: 189, y: 27 },
  guildAlert: { x: 108, y: 24 },
  streamRows: [
    { xMin: 148, span: 6, y: 104, offset: 0 },
    { xMin: 148, span: 6, y: 118, offset: 5 },
    { xMin: 148, span: 6, y: 132, offset: 9 },
    { xMin: 186, span: 42, y: 102, offset: 2 },
    { xMin: 186, span: 42, y: 110, offset: 7 },
    { xMin: 220, span: 10, y: 118, offset: 11 },
  ],
  ambientSeeds: [
    { x: 26, y: 54, dx: 6, dy: 4, phase: 0 },
    { x: 74, y: 34, dx: 5, dy: 3, phase: 5 },
    { x: 148, y: 40, dx: 7, dy: 4, phase: 9 },
    { x: 222, y: 52, dx: 6, dy: 4, phase: 13 },
    { x: 48, y: 114, dx: 6, dy: 3, phase: 3 },
    { x: 204, y: 88, dx: 6, dy: 4, phase: 11 },
  ],
};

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

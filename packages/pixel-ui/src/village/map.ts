import { RpgView } from "../types";
import {
  GLADE_ORIGIN_COL,
  GLADE_ORIGIN_ROW,
  GLADE_RECT,
  GLADE_SPAN_COLS,
  GLADE_SPAN_ROWS,
  VILLAGE_COLS,
  VILLAGE_ROWS,
  VILLAGE_TILE_SIZE,
  VillageLandmarkId,
  VillageTileKind,
  type VillageFxAnchors,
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

/** Original 16×9 Theme D2 Sanctum Glade layout projected onto the central 28×16 rect. */
const GLADE_SOURCE_16X9: ReadonlyArray<ReadonlyArray<VillageTileKind>> = [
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

function fillRect(
  grid: VillageTileKind[][],
  c0: number,
  r0: number,
  c1: number,
  r1: number,
  kind: VillageTileKind,
): void {
  for (let r = Math.max(0, r0); r <= Math.min(VILLAGE_ROWS - 1, r1); r += 1) {
    for (let c = Math.max(0, c0); c <= Math.min(VILLAGE_COLS - 1, c1); c += 1) {
      grid[r][c] = kind;
    }
  }
}

function buildBigVillageMap(): VillageTileKind[][] {
  const grid: VillageTileKind[][] = Array.from({ length: VILLAGE_ROWS }, () =>
    Array.from({ length: VILLAGE_COLS }, () => G),
  );

  // Subtle meadow texture in outer districts.
  for (let r = 0; r < VILLAGE_ROWS; r += 1) {
    for (let c = 0; c < VILLAGE_COLS; c += 1) {
      const hash = ((r * 37 + c * 17) ^ (r * c + 13)) & 15;
      if (hash === 0 || hash === 5) grid[r][c] = GF;
      else if (hash === 2 || hash === 9) grid[r][c] = GL;
    }
  }

  // Outer lush pine & oak forest border.
  for (let c = 0; c < VILLAGE_COLS; c += 1) {
    grid[0][c] = c % 3 === 0 ? PN : T;
    grid[VILLAGE_ROWS - 1][c] = c % 4 === 0 ? PN : T;
  }
  for (let r = 0; r < VILLAGE_ROWS; r += 1) {
    grid[r][0] = r % 3 === 0 ? PN : T;
    grid[r][VILLAGE_COLS - 1] = r % 2 === 0 ? T : PN;
  }

  // --- NORTH DISTRICT: Starlight Observatory & Pine Ridge ---
  fillRect(grid, 13, 1, 16, 3, PN);
  fillRect(grid, 31, 1, 34, 3, PN);
  fillRect(grid, 19, 1, 28, 4, GL);
  fillRect(grid, 21, 2, 26, 4, C);
  // Telescope pedestal centerpiece (cols 23..24, row 2)
  fillRect(grid, 23, 1, 24, 2, B);
  // North stone avenue aligned with Glade top road exit (cols 23..24)
  fillRect(grid, 23, 3, 24, 5, P);

  // --- WEST DISTRICT: Meadow Orchard & Resting Clearing ---
  fillRect(grid, 2, 6, 8, 8, T);
  fillRect(grid, 2, 16, 8, 19, T);
  fillRect(grid, 2, 9, 9, 15, GF);
  // Orchard trees framed cleanly around the meadow clearing
  grid[9][3] = T;
  grid[9][6] = T;
  grid[15][3] = T;
  grid[15][6] = T;
  // Rustic split-rail fence accent
  fillRect(grid, 2, 10, 2, 14, F);
  // West road aligned with Glade left road exit (rows 12..13)
  fillRect(grid, 3, 12, 10, 13, P);
  fillRect(grid, 5, 11, 7, 14, C);

  // --- EAST DISTRICT: Riverbank Pond, East Bridge & Lantern Dock ---
  fillRect(grid, 39, 6, 45, 9, PN);
  fillRect(grid, 38, 11, 45, 14, G);
  // Continuing stream & wider sparkling pond aligned with Glade right water exit (rows 16..18)
  fillRect(grid, 37, 16, 46, 18, W);
  fillRect(grid, 41, 14, 45, 20, W);
  fillRect(grid, 42, 13, 44, 13, W);
  // Wooden pier / lantern dock extending over the pond (walkable)
  fillRect(grid, 38, 15, 41, 15, BR);
  fillRect(grid, 39, 14, 41, 14, C);
  // Footpath linking Glade east side around the riverbank & across east bridge
  fillRect(grid, 38, 11, 38, 15, P);
  fillRect(grid, 38, 16, 39, 20, P);
  fillRect(grid, 40, 17, 45, 17, BR); // walkable east bridge across pond
  fillRect(grid, 45, 16, 46, 18, P);

  // --- SOUTH DISTRICT: Lantern Gate & Crossroads ---
  fillRect(grid, 13, 21, 18, 25, T);
  fillRect(grid, 32, 21, 37, 25, PN);
  // Continuing south stream from Glade bottom water exit (col 26)
  fillRect(grid, 26, 20, 27, 26, W);
  // South main road aligned with Glade bottom road exit (cols 23..24)
  fillRect(grid, 23, 20, 24, 25, P);
  // Crossroads cobble plaza & Lantern Gate pillars
  fillRect(grid, 20, 21, 25, 23, C);
  grid[22][21] = B; // west lantern pillar
  grid[22][24] = B; // east lantern pillar
  // Stone footbridge across south stream joining secondary path (col 29)
  fillRect(grid, 26, 22, 27, 23, BR);
  fillRect(grid, 28, 22, 31, 23, P);
  fillRect(grid, 29, 20, 29, 22, P);

  // Scenic ring connector path linking all 4 outer districts around the Sanctum Glade
  // West meadow -> North ridge
  fillRect(grid, 8, 4, 8, 12, P);
  fillRect(grid, 8, 4, 23, 4, P);
  // North ridge -> East riverbank
  fillRect(grid, 24, 4, 38, 4, P);
  fillRect(grid, 38, 4, 38, 11, P);
  // West meadow -> South gate
  fillRect(grid, 8, 13, 8, 22, P);
  fillRect(grid, 8, 22, 20, 22, P);
  // East riverbank -> South crossroads
  fillRect(grid, 29, 22, 38, 22, P);
  fillRect(grid, 38, 20, 38, 22, P);

  // Project central 16×9 Theme D2 Sanctum Glade onto cols 10..37, rows 5..20.
  for (let dr = 0; dr < GLADE_SPAN_ROWS; dr += 1) {
    const srcRow = Math.min(8, Math.floor((dr / GLADE_SPAN_ROWS) * 9));
    for (let dc = 0; dc < GLADE_SPAN_COLS; dc += 1) {
      const srcCol = Math.min(15, Math.floor((dc / GLADE_SPAN_COLS) * 16));
      grid[GLADE_ORIGIN_ROW + dr][GLADE_ORIGIN_COL + dc] = GLADE_SOURCE_16X9[srcRow][srcCol];
    }
  }

  // Ensure crisp guaranteed walkable exits seamlessly bridging Glade edges to outer roads.
  fillRect(grid, 23, 5, 24, 10, P); // north avenue into Glade plaza
  fillRect(grid, 10, 12, 19, 13, P); // west trail into Glade plaza
  fillRect(grid, 23, 15, 24, 20, P); // south avenue out of Glade plaza
  fillRect(grid, 28, 14, 31, 14, P); // bridge approach
  fillRect(grid, 29, 15, 30, 17, BR); // central wooden bridge in Glade
  fillRect(grid, 29, 18, 29, 21, P); // secondary south path out of Glade
  fillRect(grid, 26, 19, 27, 20, W); // south stream exit continuity
  fillRect(grid, 34, 16, 38, 18, W); // east stream exit continuity

  // Ensure the central Glade plaza around Sanctum Fountain is clean & walkable.
  fillRect(grid, 20, 11, 21, 14, C);
  fillRect(grid, 26, 11, 27, 14, C);
  fillRect(grid, 22, 10, 25, 10, C);
  fillRect(grid, 22, 14, 25, 15, C);
  fillRect(grid, 22, 11, 25, 13, O); // Fountain stone basin

  // Open side walkways inside Glade borders so Seraph can stroll freely to outer exits.
  fillRect(grid, 19, 10, 20, 15, C);
  fillRect(grid, 27, 12, 28, 15, P);

  return grid;
}

export const VILLAGE_MAP: ReadonlyArray<ReadonlyArray<VillageTileKind>> = buildBigVillageMap();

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

/** Map a legacy 16×9 Glade coordinate into the central 48×27 world tile space. */
function gladeCol(legacyCol: number): number {
  return GLADE_ORIGIN_COL + (legacyCol / 16) * GLADE_SPAN_COLS;
}
function gladeRow(legacyRow: number): number {
  return GLADE_ORIGIN_ROW + (legacyRow / 9) * GLADE_SPAN_ROWS;
}
function gladePxX(legacyPxX: number): number {
  return Math.round(GLADE_RECT.x + (legacyPxX / 256) * GLADE_RECT.w);
}
function gladePxY(legacyPxY: number): number {
  return Math.round(GLADE_RECT.y + (legacyPxY / 144) * GLADE_RECT.h);
}

export const VILLAGE_LANDMARKS: ReadonlyArray<VillageLandmark> = [
  // Core 5 Sanctum Glade landmarks
  {
    id: VillageLandmarkId.ArcaneLibrary,
    label: "Arcane Library",
    hint: "Open Memory",
    bounds: { col: gladeCol(3.5), row: gladeRow(1.6), w: (2.3 / 16) * GLADE_SPAN_COLS, h: (2.5 / 9) * GLADE_SPAN_ROWS },
    approach: { col: 17, row: 12 },
    targetView: RpgView.Codex,
  },
  {
    id: VillageLandmarkId.GuildBoard,
    label: "Guild Board",
    hint: "Open Quest Log",
    bounds: { col: gladeCol(6.0), row: gladeRow(2.0), w: (1.5 / 16) * GLADE_SPAN_COLS, h: (1.5 / 9) * GLADE_SPAN_ROWS },
    approach: { col: 23, row: 10 },
    targetView: RpgView.QuestLog,
  },
  {
    id: VillageLandmarkId.ForgeArmory,
    label: "Forge & Armory",
    hint: "Open Armory",
    bounds: { col: gladeCol(9.7), row: gladeRow(1.5), w: (2.8 / 16) * GLADE_SPAN_COLS, h: (2.7 / 9) * GLADE_SPAN_ROWS },
    approach: { col: 27, row: 12 },
    targetView: RpgView.Armory,
  },
  {
    id: VillageLandmarkId.SanctumFountain,
    label: "Sanctum Fountain",
    hint: "Talk to Seraph",
    bounds: { col: gladeCol(7.0), row: gladeRow(3.7), w: (2.0 / 16) * GLADE_SPAN_COLS, h: (1.9 / 9) * GLADE_SPAN_ROWS },
    approach: { col: 21, row: 14 },
    targetView: RpgView.Sanctum,
  },
  {
    id: VillageLandmarkId.CampfireHearth,
    label: "Coach Hearth",
    hint: "Check-Ins & Rhythm",
    bounds: { col: gladeCol(4.0), row: gladeRow(5.5), w: (2.4 / 16) * GLADE_SPAN_COLS, h: (2.0 / 9) * GLADE_SPAN_ROWS },
    approach: { col: 19, row: 14 },
    targetView: RpgView.QuestLog,
  },
  // 4 Outer Explorable Districts
  {
    id: VillageLandmarkId.StarObservatory,
    label: "Starlight Observatory",
    hint: "Explore Memory",
    bounds: { col: 21.5, row: 1.0, w: 5.0, h: 2.6 },
    approach: { col: 23, row: 3 },
    targetView: RpgView.Codex,
  },
  {
    id: VillageLandmarkId.RiverDock,
    label: "Lantern River Dock",
    hint: "Quest Log & Rhythm",
    bounds: { col: 39.0, row: 13.5, w: 4.5, h: 2.5 },
    approach: { col: 39, row: 15 },
    targetView: RpgView.QuestLog,
  },
  {
    id: VillageLandmarkId.MeadowOrchard,
    label: "Meadow Orchard",
    hint: "Return to Sanctum",
    bounds: { col: 3.5, row: 10.5, w: 4.2, h: 3.8 },
    approach: { col: 6, row: 12 },
    targetView: RpgView.Sanctum,
  },
  {
    id: VillageLandmarkId.LanternGate,
    label: "Lantern Gate",
    hint: "Open Armory",
    bounds: { col: 20.8, row: 21.2, w: 4.4, h: 2.6 },
    approach: { col: 23, row: 22 },
    targetView: RpgView.Armory,
  },
];

/** Data-driven FX anchor coordinates mapped into 1152×648 world pixels. */
export const VILLAGE_FX_ANCHORS: VillageFxAnchors = {
  fountain: { cx: gladePxX(128), cy: gladePxY(73) },
  campfire: { cx: gladePxX(84), cy: gladePxY(96) },
  forgeChimney: { x: gladePxX(189), y: gladePxY(27) },
  guildAlert: { x: gladePxX(108), y: gladePxY(24) },
  streamRows: [
    { xMin: gladePxX(148), span: 16, y: gladePxY(104), offset: 0 },
    { xMin: gladePxX(148), span: 16, y: gladePxY(118), offset: 5 },
    { xMin: gladePxX(148), span: 16, y: gladePxY(132), offset: 9 },
    { xMin: gladePxX(186), span: 110, y: gladePxY(102), offset: 2 },
    { xMin: gladePxX(186), span: 110, y: gladePxY(110), offset: 7 },
    // Outer East pond sparkles
    { xMin: 42 * VILLAGE_TILE_SIZE, span: 68, y: 15 * VILLAGE_TILE_SIZE + 8, offset: 3 },
    { xMin: 41 * VILLAGE_TILE_SIZE + 12, span: 84, y: 18 * VILLAGE_TILE_SIZE + 6, offset: 8 },
    // Outer South stream sparkles
    { xMin: 26 * VILLAGE_TILE_SIZE + 6, span: 28, y: 24 * VILLAGE_TILE_SIZE + 10, offset: 4 },
  ],
  ambientSeeds: [
    { x: gladePxX(26), y: gladePxY(54), dx: 12, dy: 8, phase: 0 },
    { x: gladePxX(74), y: gladePxY(34), dx: 10, dy: 6, phase: 5 },
    { x: gladePxX(148), y: gladePxY(40), dx: 14, dy: 8, phase: 9 },
    { x: gladePxX(222), y: gladePxY(52), dx: 12, dy: 8, phase: 13 },
    { x: gladePxX(48), y: gladePxY(114), dx: 12, dy: 6, phase: 3 },
    { x: gladePxX(204), y: gladePxY(88), dx: 12, dy: 8, phase: 11 },
    // Outer district fireflies / pollen
    { x: 560, y: 68, dx: 16, dy: 10, phase: 2 },
    { x: 140, y: 310, dx: 14, dy: 10, phase: 7 },
    { x: 990, y: 370, dx: 16, dy: 10, phase: 10 },
    { x: 580, y: 560, dx: 14, dy: 8, phase: 4 },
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

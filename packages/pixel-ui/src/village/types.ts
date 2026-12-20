import type { RpgView } from "../types";

export const VILLAGE_TILE_SIZE = 24;
export const VILLAGE_COLS = 48;
export const VILLAGE_ROWS = 27;
export const VILLAGE_WIDTH = VILLAGE_COLS * VILLAGE_TILE_SIZE; // 1152
export const VILLAGE_HEIGHT = VILLAGE_ROWS * VILLAGE_TILE_SIZE; // 648

/** Central Theme D2 Sanctum Glade placement inside the 48×27 world (tile-aligned). */
export const GLADE_ORIGIN_COL = 10;
export const GLADE_ORIGIN_ROW = 5;
export const GLADE_SPAN_COLS = 28;
export const GLADE_SPAN_ROWS = 16;
export const GLADE_RECT = {
  x: GLADE_ORIGIN_COL * VILLAGE_TILE_SIZE, // 240
  y: GLADE_ORIGIN_ROW * VILLAGE_TILE_SIZE, // 120
  w: GLADE_SPAN_COLS * VILLAGE_TILE_SIZE, // 672
  h: GLADE_SPAN_ROWS * VILLAGE_TILE_SIZE, // 384
} as const;

export enum VillageCanvasVariant {
  Fullscreen = "fullscreen",
  Compact = "compact",
}

export enum VillageZoomMode {
  Wide = "wide",
  Cozy = "cozy",
}

export interface VillageStreamRowAnchor {
  xMin: number;
  span: number;
  y: number;
  offset: number;
}

export interface VillageAmbientSeed {
  x: number;
  y: number;
  dx: number;
  dy: number;
  phase: number;
}

export interface VillageFxAnchors {
  fountain: { cx: number; cy: number };
  campfire: { cx: number; cy: number };
  forgeChimney: { x: number; y: number };
  guildAlert: { x: number; y: number };
  streamRows: ReadonlyArray<VillageStreamRowAnchor>;
  ambientSeeds: ReadonlyArray<VillageAmbientSeed>;
}

export enum VillageActivityKind {
  None = "none",
  ToolForge = "tool_forge",
  MemoryArchive = "memory_archive",
  CoachHearth = "coach_hearth",
}

export enum VillageTimeOfDay {
  Dawn = "dawn",
  Day = "day",
  Dusk = "dusk",
  Starlight = "starlight",
}

export enum VillageLandmarkId {
  ArcaneLibrary = "arcane_library",
  GuildBoard = "guild_board",
  ForgeArmory = "forge_armory",
  SanctumFountain = "sanctum_fountain",
  CampfireHearth = "campfire_hearth",
  StarObservatory = "star_observatory",
  RiverDock = "river_dock",
  MeadowOrchard = "meadow_orchard",
  LanternGate = "lantern_gate",
}

export enum VillageFacing {
  Down = "down",
  Up = "up",
  Left = "left",
  Right = "right",
}

export enum VillageTileKind {
  Grass = "grass",
  GrassFlower = "grass_flower",
  GrassLush = "grass_lush",
  Path = "path",
  Cobble = "cobble",
  Water = "water",
  Bridge = "bridge",
  Tree = "tree",
  Pine = "pine",
  Fence = "fence",
  Building = "building",
  Fountain = "fountain",
  Hearth = "hearth",
}

export enum VillageEmote {
  None = "none",
  Listen = "listen",
  Think = "think",
  Speak = "speak",
  Alert = "alert",
}

export interface VillagePoint {
  col: number;
  row: number;
}

export interface VillageLandmarkBounds {
  col: number;
  row: number;
  w: number;
  h: number;
}

export interface VillageLandmark {
  id: VillageLandmarkId;
  label: string;
  hint: string;
  bounds: VillageLandmarkBounds;
  approach: VillagePoint;
  targetView: RpgView;
}

export interface VillageAgentState {
  tile: VillagePoint;
  pxX: number;
  pxY: number;
  facing: VillageFacing;
  path: VillagePoint[];
  targetLandmark: VillageLandmarkId;
  dwellTicks: number;
  walkPhase: number;
  moving: boolean;
  seed: number;
}

export interface VillagePalette {
  timeOfDay: VillageTimeOfDay;
  outline: string;
  grassBase: string;
  grassLight: string;
  grassDark: string;
  flowerA: string;
  flowerB: string;
  pathBase: string;
  pathEdge: string;
  pathHi: string;
  cobbleBase: string;
  cobbleLight: string;
  cobbleDark: string;
  waterDeep: string;
  waterMid: string;
  waterFoam: string;
  woodDark: string;
  woodMid: string;
  woodLight: string;
  leafDark: string;
  leafMid: string;
  leafLight: string;
  wallBase: string;
  wallShade: string;
  roofLib: string;
  roofLibHi: string;
  roofForge: string;
  roofForgeHi: string;
  windowGlow: string;
  accentGold: string;
  robeDark: string;
  robeMid: string;
  robeLight: string;
  eyeGlow: string;
  colors: ReadonlyArray<string>;
}

export interface PixelRenderSurface {
  fillStyle: string | CanvasGradient | CanvasPattern;
  globalAlpha: number;
  imageSmoothingEnabled: boolean;
  fillRect(x: number, y: number, w: number, h: number): void;
  clearRect(x: number, y: number, w: number, h: number): void;
}

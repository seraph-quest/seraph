import { VILLAGE_MAP } from "./map";
import {
  GLADE_RECT,
  VILLAGE_COLS,
  VILLAGE_HEIGHT,
  VILLAGE_ROWS,
  VILLAGE_TILE_SIZE,
  VILLAGE_WIDTH,
  VillageTileKind,
  VillageTimeOfDay,
} from "./types";

interface ThemeTerrainColors {
  grassBase: string;
  grassLight: string;
  grassMid: string;
  grassDark: string;
  pathBase: string;
  pathEdge: string;
  pathSpeck: string;
  cobbleBase: string;
  cobbleLight: string;
  cobbleDark: string;
  waterDeep: string;
  waterMid: string;
  waterRim: string;
  woodDark: string;
  woodMid: string;
  woodLight: string;
  leafDark: string;
  leafMid: string;
  leafLight: string;
  pineDark: string;
  pineMid: string;
  pineLight: string;
  flowerA: string;
  flowerB: string;
  lanternGlow: string;
  stoneDark: string;
  stoneLight: string;
}

/** Exact RGB palette colors sampled from village-glade-sunlit.png & village-glade-starlight.png. */
const TERRAIN_THEME_COLORS: Readonly<Record<VillageTimeOfDay, ThemeTerrainColors>> = {
  [VillageTimeOfDay.Day]: {
    grassBase: "#8fc24b",
    grassLight: "#98cf5c",
    grassMid: "#72b74a",
    grassDark: "#549e48",
    pathBase: "#eec573",
    pathEdge: "#cfa256",
    pathSpeck: "#f6d998",
    cobbleBase: "#c9b595",
    cobbleLight: "#e5d5b6",
    cobbleDark: "#8f7a5b",
    waterDeep: "#2c99a0",
    waterMid: "#49cdc6",
    waterRim: "#8cebe4",
    woodDark: "#5e3820",
    woodMid: "#915b39",
    woodLight: "#bc8254",
    leafDark: "#3d8d4b",
    leafMid: "#5eaa4a",
    leafLight: "#8fc548",
    pineDark: "#245940",
    pineMid: "#36784f",
    pineLight: "#5ca65a",
    flowerA: "#fff6d6",
    flowerB: "#fb923c",
    lanternGlow: "#fde047",
    stoneDark: "#6a645a",
    stoneLight: "#d9ccb4",
  },
  [VillageTimeOfDay.Dawn]: {
    grassBase: "#86b856",
    grassLight: "#97cb68",
    grassMid: "#69aa50",
    grassDark: "#4a8e4a",
    pathBase: "#ebb97e",
    pathEdge: "#c99560",
    pathSpeck: "#f7d4a8",
    cobbleBase: "#c8b2a0",
    cobbleLight: "#ebd7c2",
    cobbleDark: "#887266",
    waterDeep: "#32849e",
    waterMid: "#59bcc2",
    waterRim: "#ffd8c4",
    woodDark: "#593226",
    woodMid: "#8c523b",
    woodLight: "#bd7c59",
    leafDark: "#357c4b",
    leafMid: "#589e52",
    leafLight: "#92c45a",
    pineDark: "#224e42",
    pineMid: "#346e52",
    pineLight: "#5b9b60",
    flowerA: "#ffe9d2",
    flowerB: "#ff8fab",
    lanternGlow: "#ffdc6b",
    stoneDark: "#635c5a",
    stoneLight: "#decbc0",
  },
  [VillageTimeOfDay.Dusk]: {
    grassBase: "#578c52",
    grassLight: "#6ca35c",
    grassMid: "#43754a",
    grassDark: "#2f593f",
    pathBase: "#c99765",
    pathEdge: "#9c6e46",
    pathSpeck: "#e0b583",
    cobbleBase: "#a39188",
    cobbleLight: "#d1bfb1",
    cobbleDark: "#685a5c",
    waterDeep: "#25587c",
    waterMid: "#3c86a3",
    waterRim: "#f2c19c",
    woodDark: "#462820",
    woodMid: "#734232",
    woodLight: "#a36549",
    leafDark: "#24543e",
    leafMid: "#3c7848",
    leafLight: "#6d9e52",
    pineDark: "#1a3c3a",
    pineMid: "#28584a",
    pineLight: "#447e54",
    flowerA: "#ffe2b8",
    flowerB: "#f27d9b",
    lanternGlow: "#ffc44f",
    stoneDark: "#4e4648",
    stoneLight: "#b8a69e",
  },
  [VillageTimeOfDay.Starlight]: {
    grassBase: "#1b5054",
    grassLight: "#2c5f62",
    grassMid: "#14454e",
    grassDark: "#0e3a4b",
    pathBase: "#716065",
    pathEdge: "#4e414a",
    pathSpeck: "#8f7a7e",
    cobbleBase: "#514a60",
    cobbleLight: "#766d85",
    cobbleDark: "#2e283b",
    waterDeep: "#072942",
    waterMid: "#1c50a2",
    waterRim: "#5c9ce6",
    woodDark: "#261b29",
    woodMid: "#443242",
    woodLight: "#664d5e",
    leafDark: "#072942",
    leafMid: "#15455a",
    leafLight: "#296973",
    pineDark: "#072236",
    pineMid: "#113a4f",
    pineLight: "#205a68",
    flowerA: "#fde047",
    flowerB: "#7dd3fc",
    lanternGlow: "#fcd34d",
    stoneDark: "#262338",
    stoneLight: "#68627d",
  },
};

const cachedCanvases = new Map<VillageTimeOfDay, HTMLCanvasElement>();

function pxRect(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  w: number,
  h: number,
  color: string,
): void {
  ctx.fillStyle = color;
  ctx.fillRect(Math.floor(x), Math.floor(y), Math.floor(w), Math.floor(h));
}

function drawTree(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  c: ThemeTerrainColors,
  isPine: boolean,
): void {
  // Ground shadow
  pxRect(ctx, x + 3, y + 18, 18, 5, "rgba(0,0,0,0.2)");
  // Trunk
  pxRect(ctx, x + 9, y + 15, 6, 8, c.woodDark);
  pxRect(ctx, x + 10, y + 15, 3, 7, c.woodMid);
  if (isPine) {
    pxRect(ctx, x + 3, y + 12, 18, 6, c.pineDark);
    pxRect(ctx, x + 5, y + 8, 14, 6, c.pineMid);
    pxRect(ctx, x + 7, y + 4, 10, 5, c.pineMid);
    pxRect(ctx, x + 9, y + 1, 6, 4, c.pineLight);
    pxRect(ctx, x + 6, y + 9, 5, 2, c.pineLight);
  } else {
    pxRect(ctx, x + 2, y + 6, 20, 12, c.leafDark);
    pxRect(ctx, x + 4, y + 2, 16, 12, c.leafMid);
    pxRect(ctx, x + 6, y + 3, 10, 6, c.leafLight);
    pxRect(ctx, x + 12, y + 8, 6, 4, c.leafLight);
  }
}

function drawLanternPost(
  ctx: CanvasRenderingContext2D,
  x: number,
  y: number,
  c: ThemeTerrainColors,
  glowAlpha: number,
): void {
  ctx.globalAlpha = glowAlpha;
  pxRect(ctx, x - 6, y - 4, 16, 14, c.lanternGlow);
  ctx.globalAlpha = 1;
  pxRect(ctx, x, y + 6, 4, 14, c.stoneDark);
  pxRect(ctx, x - 2, y + 1, 8, 6, c.stoneDark);
  pxRect(ctx, x - 1, y + 2, 6, 4, c.lanternGlow);
  pxRect(ctx, x - 2, y - 1, 8, 2, c.stoneLight);
}

function drawTile(
  ctx: CanvasRenderingContext2D,
  col: number,
  row: number,
  kind: VillageTileKind,
  c: ThemeTerrainColors,
): void {
  const x = col * VILLAGE_TILE_SIZE;
  const y = row * VILLAGE_TILE_SIZE;
  const s = VILLAGE_TILE_SIZE;
  const seed = (col * 31 + row * 17) & 15;

  // Always lay base Theme D2 grass underneath so edges blend softly.
  pxRect(ctx, x, y, s, s, seed % 5 === 0 ? c.grassMid : c.grassBase);
  if (seed % 3 === 0) {
    pxRect(ctx, x + (seed % 14), y + ((seed * 3) % 14), 4, 2, c.grassLight);
  } else if (seed % 4 === 1) {
    pxRect(ctx, x + 2 + (seed % 12), y + 4 + ((seed * 2) % 12), 4, 2, c.grassDark);
  }

  switch (kind) {
    case VillageTileKind.GrassLush:
      pxRect(ctx, x + 3, y + 5, 6, 3, c.grassLight);
      pxRect(ctx, x + 13, y + 14, 7, 3, c.grassMid);
      break;
    case VillageTileKind.GrassFlower:
      pxRect(ctx, x + 5, y + 7, 3, 3, c.flowerA);
      pxRect(ctx, x + 6, y + 8, 1, 1, c.lanternGlow);
      if (seed % 2 === 0) {
        pxRect(ctx, x + 15, y + 15, 3, 3, c.flowerB);
      }
      break;
    case VillageTileKind.Path:
      pxRect(ctx, x, y, s, s, c.pathBase);
      if (seed % 2 === 0) pxRect(ctx, x + 3, y + 4, 4, 2, c.pathSpeck);
      if (seed % 3 === 0) pxRect(ctx, x + 14, y + 15, 4, 2, c.pathEdge);
      // Soft edge border where adjacent to non-path tiles
      if (row > 0 && VILLAGE_MAP[row - 1][col] !== VillageTileKind.Path && VILLAGE_MAP[row - 1][col] !== VillageTileKind.Cobble) {
        pxRect(ctx, x, y, s, 2, c.pathEdge);
      }
      if (row < VILLAGE_ROWS - 1 && VILLAGE_MAP[row + 1][col] !== VillageTileKind.Path && VILLAGE_MAP[row + 1][col] !== VillageTileKind.Cobble) {
        pxRect(ctx, x, y + s - 2, s, 2, c.pathEdge);
      }
      break;
    case VillageTileKind.Cobble:
      pxRect(ctx, x, y, s, s, c.cobbleDark);
      pxRect(ctx, x + 1, y + 1, 10, 10, c.cobbleBase);
      pxRect(ctx, x + 13, y + 1, 10, 10, c.cobbleLight);
      pxRect(ctx, x + 1, y + 13, 10, 10, c.cobbleLight);
      pxRect(ctx, x + 13, y + 13, 10, 10, c.cobbleBase);
      break;
    case VillageTileKind.Water:
      pxRect(ctx, x, y, s, s, c.waterDeep);
      pxRect(ctx, x + 2, y + 2, s - 4, s - 4, c.waterMid);
      if (seed % 2 === 0) pxRect(ctx, x + 5, y + 7, 6, 2, c.waterRim);
      break;
    case VillageTileKind.Bridge:
      pxRect(ctx, x, y, s, s, c.waterDeep);
      pxRect(ctx, x, y + 1, s, s - 2, c.woodDark);
      for (let i = 0; i < 4; i += 1) {
        pxRect(ctx, x + i * 6 + 1, y + 3, 4, s - 6, i % 2 === 0 ? c.woodMid : c.woodLight);
      }
      pxRect(ctx, x, y, s, 2, c.woodLight);
      pxRect(ctx, x, y + s - 2, s, 2, c.woodDark);
      break;
    case VillageTileKind.Fence:
      pxRect(ctx, x + 3, y + 4, 4, 16, c.woodDark);
      pxRect(ctx, x + 17, y + 4, 4, 16, c.woodDark);
      pxRect(ctx, x + 1, y + 8, 22, 3, c.woodMid);
      pxRect(ctx, x + 1, y + 14, 22, 3, c.woodMid);
      break;
    case VillageTileKind.Tree:
      drawTree(ctx, x, y, c, false);
      break;
    case VillageTileKind.Pine:
      drawTree(ctx, x, y, c, true);
      break;
    default:
      break;
  }
}

function drawOuterDistrictLandmarks(
  ctx: CanvasRenderingContext2D,
  c: ThemeTerrainColors,
  isNight: boolean,
): void {
  const glow = isNight ? 0.28 : 0.14;

  // --- NORTH: Starlight Observatory dome & rune pillars ---
  const ox = 23 * VILLAGE_TILE_SIZE;
  const oy = 1 * VILLAGE_TILE_SIZE;
  pxRect(ctx, ox - 4, oy + 6, 56, 36, c.stoneDark);
  pxRect(ctx, ox, oy + 10, 48, 28, c.stoneLight);
  // Brass celestial ring & dome
  pxRect(ctx, ox + 10, oy + 2, 28, 20, "#243b6e");
  pxRect(ctx, ox + 14, oy + 0, 20, 12, "#3b5ea8");
  pxRect(ctx, ox + 18, oy + 4, 12, 4, c.lanternGlow);
  pxRect(ctx, ox + 20, oy + 18, 8, 12, c.woodDark);
  drawLanternPost(ctx, ox - 14, oy + 32, c, glow);
  drawLanternPost(ctx, ox + 58, oy + 32, c, glow);

  // --- EAST: Riverbank Lantern Dock posts ---
  drawLanternPost(ctx, 39 * VILLAGE_TILE_SIZE + 10, 13 * VILLAGE_TILE_SIZE + 18, c, glow);
  drawLanternPost(ctx, 41 * VILLAGE_TILE_SIZE + 12, 13 * VILLAGE_TILE_SIZE + 18, c, glow);
  // Mooring bollards on wooden pier
  pxRect(ctx, 38 * VILLAGE_TILE_SIZE + 4, 15 * VILLAGE_TILE_SIZE + 2, 4, 10, c.woodDark);
  pxRect(ctx, 41 * VILLAGE_TILE_SIZE + 16, 15 * VILLAGE_TILE_SIZE + 2, 4, 10, c.woodDark);

  // --- WEST: Meadow Orchard bench & resting lantern ---
  const bx = 5 * VILLAGE_TILE_SIZE + 8;
  const by = 11 * VILLAGE_TILE_SIZE + 4;
  pxRect(ctx, bx, by + 6, 32, 8, c.woodDark);
  pxRect(ctx, bx + 2, by + 4, 28, 6, c.woodLight);
  drawLanternPost(ctx, 7 * VILLAGE_TILE_SIZE + 10, 11 * VILLAGE_TILE_SIZE, c, glow);

  // --- SOUTH: Twin Stone Lantern Gate pillars ---
  const gx = 21 * VILLAGE_TILE_SIZE;
  const gy = 22 * VILLAGE_TILE_SIZE;
  pxRect(ctx, gx + 4, gy - 6, 16, 26, c.stoneDark);
  pxRect(ctx, gx + 6, gy - 4, 12, 22, c.stoneLight);
  drawLanternPost(ctx, gx + 10, gy - 12, c, glow);
  pxRect(ctx, gx + 3 * VILLAGE_TILE_SIZE + 4, gy - 6, 16, 26, c.stoneDark);
  pxRect(ctx, gx + 3 * VILLAGE_TILE_SIZE + 6, gy - 4, 12, 22, c.stoneLight);
  drawLanternPost(ctx, gx + 3 * VILLAGE_TILE_SIZE + 10, gy - 12, c, glow);
  // Arch beam joining the gate
  pxRect(ctx, gx + 4, gy - 10, 3 * VILLAGE_TILE_SIZE + 16, 6, c.woodDark);
  pxRect(ctx, gx + 6, gy - 9, 3 * VILLAGE_TILE_SIZE + 12, 3, c.woodMid);
}

/**
 * Softly frames the central 672×384 Theme D2 Glade rect onto the outer terrain
 * using subtle feathered grass/edge blending so there is no stark box seam.
 */
function drawGladeSeamBlend(ctx: CanvasRenderingContext2D, c: ThemeTerrainColors): void {
  const { x, y, w, h } = GLADE_RECT;
  ctx.globalAlpha = 0.22;
  pxRect(ctx, x - 4, y - 4, w + 8, 6, c.grassDark);
  pxRect(ctx, x - 4, y + h - 2, w + 8, 6, c.grassDark);
  pxRect(ctx, x - 4, y, 6, h, c.grassDark);
  pxRect(ctx, x + w - 2, y, 6, h, c.grassDark);
  ctx.globalAlpha = 1;
}

export function getOrBuildTerrainCanvas(timeOfDay: VillageTimeOfDay): HTMLCanvasElement | null {
  if (typeof document === "undefined") {
    return null;
  }
  const existing = cachedCanvases.get(timeOfDay);
  if (existing) {
    return existing;
  }
  const canvas = document.createElement("canvas");
  canvas.width = VILLAGE_WIDTH;
  canvas.height = VILLAGE_HEIGHT;
  let ctx: CanvasRenderingContext2D | null = null;
  try {
    ctx = canvas.getContext("2d");
  } catch {
    return null;
  }
  if (!ctx) {
    return null;
  }
  const colors = TERRAIN_THEME_COLORS[timeOfDay];
  ctx.imageSmoothingEnabled = false;
  for (let r = 0; r < VILLAGE_ROWS; r += 1) {
    for (let c = 0; c < VILLAGE_COLS; c += 1) {
      drawTile(ctx, c, r, VILLAGE_MAP[r][c], colors);
    }
  }
  drawGladeSeamBlend(ctx, colors);
  drawOuterDistrictLandmarks(ctx, colors, timeOfDay === VillageTimeOfDay.Starlight);
  cachedCanvases.set(timeOfDay, canvas);
  return canvas;
}

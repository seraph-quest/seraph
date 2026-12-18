import { CompanionState } from "../types";
import { getLandmarkById, getTileAt, isTileWalkable, VILLAGE_LANDMARKS } from "./map";
import { drawEmoteSprite, drawSeraphSprite } from "./sprites";
import {
  VILLAGE_COLS,
  VILLAGE_HEIGHT,
  VILLAGE_ROWS,
  VILLAGE_TILE_SIZE,
  VILLAGE_WIDTH,
  VillageEmote,
  VillageLandmarkId,
  VillageTileKind,
  VillageTimeOfDay,
  type PixelRenderSurface,
  type VillageAgentState,
  type VillageLandmark,
  type VillagePalette,
} from "./types";

export interface RenderVillageParams {
  palette: VillagePalette;
  timeOfDay: VillageTimeOfDay;
  agent: VillageAgentState;
  companionState: CompanionState;
  tick: number;
  hoveredLandmark: VillageLandmarkId | null;
  pendingApprovals: number;
  rms: number;
}

function px(n: number): number {
  return Math.floor(n);
}

function rect(ctx: PixelRenderSurface, x: number, y: number, w: number, h: number, color: string): void {
  ctx.fillStyle = color;
  ctx.fillRect(px(x), px(y), px(w), px(h));
}

function isPathLike(tile: VillageTileKind | null): boolean {
  return tile === VillageTileKind.Path || tile === VillageTileKind.Cobble || tile === VillageTileKind.Bridge;
}

function drawGrassTile(
  ctx: PixelRenderSurface,
  x: number,
  y: number,
  col: number,
  row: number,
  kind: VillageTileKind,
  p: VillagePalette,
): void {
  rect(ctx, x, y, 16, 16, p.grassBase);
  const h = (col * 37 + row * 17) & 15;
  // Subtle dappled blades (never noisy).
  rect(ctx, x + (h % 9) + 1, y + ((h * 3) % 10) + 2, 2, 1, p.grassLight);
  rect(ctx, x + ((h + 6) % 11) + 1, y + ((h + 5) % 9) + 4, 1, 2, p.grassDark);
  if (kind === VillageTileKind.GrassLush) {
    rect(ctx, x + 2, y + 3, 2, 1, p.grassDark);
    rect(ctx, x + 3, y + 2, 1, 2, p.grassLight);
    rect(ctx, x + 10, y + 9, 2, 1, p.grassDark);
    rect(ctx, x + 11, y + 8, 1, 2, p.grassLight);
    rect(ctx, x + 6, y + 12, 3, 1, p.grassLight);
  } else if (kind === VillageTileKind.GrassFlower) {
    const petalA = (col + row) % 2 === 0 ? p.flowerA : p.flowerB;
    const petalB = (col + row) % 2 === 0 ? p.flowerB : p.flowerA;
    rect(ctx, x + 3, y + 4, 2, 2, petalA);
    rect(ctx, x + 4, y + 5, 1, 1, p.accentGold);
    rect(ctx, x + 11, y + 10, 2, 2, petalB);
    rect(ctx, x + 11, y + 11, 1, 1, p.accentGold);
    rect(ctx, x + 8, y + 3, 1, 1, p.flowerA);
  }
}

function drawPathTile(
  ctx: PixelRenderSurface,
  x: number,
  y: number,
  col: number,
  row: number,
  p: VillagePalette,
): void {
  rect(ctx, x, y, 16, 16, p.pathBase);
  const n = isPathLike(getTileAt(col, row - 1));
  const s = isPathLike(getTileAt(col, row + 1));
  const w = isPathLike(getTileAt(col - 1, row));
  const e = isPathLike(getTileAt(col + 1, row));
  if (!n) rect(ctx, x, y, 16, 2, p.pathEdge);
  if (!s) rect(ctx, x, y + 14, 16, 2, p.pathEdge);
  if (!w) rect(ctx, x, y, 2, 16, p.pathEdge);
  if (!e) rect(ctx, x + 14, y, 2, 16, p.pathEdge);
  // Warm pebble speckles.
  rect(ctx, x + 4, y + 5, 2, 1, p.pathHi);
  rect(ctx, x + 10, y + 10, 2, 1, p.pathHi);
  if ((col + row) % 2 === 0) {
    rect(ctx, x + 7, y + 3, 1, 1, p.pathEdge);
  }
}

function drawCobbleTile(
  ctx: PixelRenderSurface,
  x: number,
  y: number,
  col: number,
  row: number,
  p: VillagePalette,
): void {
  rect(ctx, x, y, 16, 16, p.cobbleDark);
  // Staggered rounded flagstones.
  rect(ctx, x + 1, y + 1, 6, 6, p.cobbleBase);
  rect(ctx, x + 2, y + 1, 4, 1, p.cobbleLight);
  rect(ctx, x + 8, y + 1, 7, 6, p.cobbleBase);
  rect(ctx, x + 9, y + 1, 5, 1, p.cobbleLight);

  rect(ctx, x + 1, y + 8, 9, 7, p.cobbleBase);
  rect(ctx, x + 2, y + 8, 7, 1, p.cobbleLight);
  rect(ctx, x + 11, y + 8, 4, 7, p.cobbleBase);
  rect(ctx, x + 12, y + 8, 2, 1, p.cobbleLight);

  // Subtle gold trim on outer plaza edge.
  if (getTileAt(col, row - 1) !== VillageTileKind.Cobble && getTileAt(col, row - 1) !== VillageTileKind.Fountain) {
    rect(ctx, x, y, 16, 1, p.pathEdge);
  }
  if (getTileAt(col, row + 1) !== VillageTileKind.Cobble && getTileAt(col, row + 1) !== VillageTileKind.Fountain) {
    rect(ctx, x, y + 15, 16, 1, p.outline);
  }
}

function drawWaterTile(
  ctx: PixelRenderSurface,
  x: number,
  y: number,
  col: number,
  row: number,
  tick: number,
  p: VillagePalette,
): void {
  rect(ctx, x, y, 16, 16, p.waterMid);
  const topLand = getTileAt(col, row - 1) !== VillageTileKind.Water && getTileAt(col, row - 1) !== VillageTileKind.Bridge;
  const leftLand = getTileAt(col - 1, row) !== VillageTileKind.Water && getTileAt(col - 1, row) !== VillageTileKind.Bridge;
  const rightLand = getTileAt(col + 1, row) !== VillageTileKind.Water && getTileAt(col + 1, row) !== VillageTileKind.Bridge;
  const bottomLand = getTileAt(col, row + 1) !== VillageTileKind.Water && getTileAt(col, row + 1) !== VillageTileKind.Bridge;

  if (topLand) {
    rect(ctx, x, y, 16, 2, p.pathEdge);
    rect(ctx, x, y + 2, 16, 2, p.waterDeep);
    rect(ctx, x + 1, y + 4, 5, 1, p.waterFoam);
    rect(ctx, x + 10, y + 4, 4, 1, p.waterFoam);
  }
  if (bottomLand) {
    rect(ctx, x, y + 14, 16, 2, p.pathEdge);
    rect(ctx, x, y + 12, 16, 2, p.waterDeep);
  }
  if (leftLand) {
    rect(ctx, x, y, 2, 16, p.pathEdge);
    rect(ctx, x + 2, y, 2, 16, p.waterDeep);
  }
  if (rightLand) {
    rect(ctx, x + 14, y, 2, 16, p.pathEdge);
    rect(ctx, x + 12, y, 2, 16, p.waterDeep);
  }

  // Animated 2-phase water shimmer ripples.
  const phase = Math.floor(tick / 5);
  const rx = ((col * 5 + phase) % 10) + 2;
  const ry = ((row * 7 + (phase % 2) * 3) % 8) + 4;
  rect(ctx, x + rx, y + ry, 4, 1, p.waterFoam);
  rect(ctx, x + ((rx + 6) % 11) + 2, y + ((ry + 4) % 9) + 3, 2, 1, p.waterDeep);
  if ((col + row + phase) % 5 === 0) {
    rect(ctx, x + ((col * 3 + 5) % 10) + 3, y + ((row * 5 + 3) % 8) + 4, 1, 1, p.accentGold);
  }
}

function drawBridgeTile(ctx: PixelRenderSurface, x: number, y: number, p: VillagePalette): void {
  rect(ctx, x, y, 16, 16, p.waterMid);
  // Wooden bridge planks + approach steps.
  rect(ctx, x + 1, y, 14, 16, p.woodDark);
  for (let pyOff = 1; pyOff < 16; pyOff += 3) {
    rect(ctx, x + 2, y + pyOff, 12, 2, p.woodMid);
    rect(ctx, x + 3, y + pyOff, 8, 1, p.woodLight);
  }
  rect(ctx, x + 2, y - 1, 12, 1, p.woodDark);
  rect(ctx, x + 2, y + 16, 12, 1, p.woodDark);
  // Wooden railings + posts.
  rect(ctx, x, y, 2, 16, p.woodDark);
  rect(ctx, x + 14, y, 2, 16, p.woodDark);
  rect(ctx, x, y + 1, 2, 3, p.woodLight);
  rect(ctx, x + 14, y + 1, 2, 3, p.woodLight);
  rect(ctx, x, y + 12, 2, 3, p.woodLight);
  rect(ctx, x + 14, y + 12, 2, 3, p.woodLight);
}

function drawFenceTile(ctx: PixelRenderSurface, x: number, y: number, p: VillagePalette): void {
  rect(ctx, x, y + 6, 16, 2, p.outline);
  rect(ctx, x, y + 7, 16, 2, p.woodMid);
  rect(ctx, x, y + 11, 16, 2, p.woodDark);
  // Posts.
  rect(ctx, x + 2, y + 4, 3, 10, p.outline);
  rect(ctx, x + 3, y + 5, 1, 8, p.woodLight);
  rect(ctx, x + 11, y + 4, 3, 10, p.outline);
  rect(ctx, x + 12, y + 5, 1, 8, p.woodLight);
}

function drawTreeTile(ctx: PixelRenderSurface, x: number, y: number, p: VillagePalette): void {
  // Ground shadow.
  ctx.globalAlpha = 0.28;
  rect(ctx, x + 2, y + 12, 12, 3, p.outline);
  ctx.globalAlpha = 1;
  // Trunk.
  rect(ctx, x + 6, y + 10, 4, 5, p.outline);
  rect(ctx, x + 7, y + 10, 2, 4, p.woodMid);
  // Layered rounded GBA canopy.
  rect(ctx, x + 2, y + 2, 12, 9, p.outline);
  rect(ctx, x + 4, y + 1, 8, 11, p.outline);
  rect(ctx, x + 3, y + 3, 10, 7, p.leafDark);
  rect(ctx, x + 4, y + 2, 8, 7, p.leafMid);
  rect(ctx, x + 2, y + 4, 12, 4, p.leafMid);
  rect(ctx, x + 4, y + 2, 5, 3, p.leafLight);
  rect(ctx, x + 3, y + 4, 3, 2, p.leafLight);
  rect(ctx, x + 10, y + 3, 2, 2, p.leafLight);
}

function drawPineTile(ctx: PixelRenderSurface, x: number, y: number, p: VillagePalette): void {
  ctx.globalAlpha = 0.28;
  rect(ctx, x + 3, y + 13, 10, 2, p.outline);
  ctx.globalAlpha = 1;
  rect(ctx, x + 6, y + 11, 4, 4, p.woodDark);
  // Lower bough.
  rect(ctx, x + 2, y + 8, 12, 4, p.outline);
  rect(ctx, x + 3, y + 9, 10, 2, p.leafDark);
  rect(ctx, x + 4, y + 8, 8, 2, p.leafMid);
  // Mid bough.
  rect(ctx, x + 3, y + 5, 10, 4, p.outline);
  rect(ctx, x + 4, y + 6, 8, 2, p.leafMid);
  rect(ctx, x + 5, y + 5, 4, 1, p.leafLight);
  // Top bough.
  rect(ctx, x + 5, y + 2, 6, 4, p.outline);
  rect(ctx, x + 6, y + 2, 4, 3, p.leafMid);
  rect(ctx, x + 6, y + 2, 2, 2, p.leafLight);
  rect(ctx, x + 7, y + 1, 2, 1, p.leafLight);
}

function drawArcaneLibrary(ctx: PixelRenderSurface, p: VillagePalette, tick: number): void {
  // Bounds: col 1..4, row 0..2 => x=16, y=0, w=64, h=48.
  const x = 16;
  const y = 0;
  // Soft building drop shadow.
  ctx.globalAlpha = 0.26;
  rect(ctx, x + 2, y + 45, 60, 5, p.outline);
  ctx.globalAlpha = 1;

  // Walls (lower 22px).
  rect(ctx, x + 4, y + 24, 56, 22, p.outline);
  rect(ctx, x + 5, y + 25, 54, 20, p.wallBase);
  rect(ctx, x + 5, y + 41, 54, 4, p.wallShade);
  // Timber beams.
  rect(ctx, x + 5, y + 25, 3, 20, p.woodMid);
  rect(ctx, x + 56, y + 25, 3, 20, p.woodMid);
  rect(ctx, x + 19, y + 25, 2, 20, p.woodDark);
  rect(ctx, x + 43, y + 25, 2, 20, p.woodDark);

  // Shingled sapphire roof.
  rect(ctx, x + 1, y + 12, 62, 15, p.outline);
  rect(ctx, x + 6, y + 6, 52, 9, p.outline);
  rect(ctx, x + 2, y + 13, 60, 13, p.roofLib);
  rect(ctx, x + 7, y + 7, 50, 7, p.roofLib);
  for (let row = 0; row < 4; row += 1) {
    const ry = y + 8 + row * 4;
    for (let sx = 0; sx < 52; sx += 8) {
      rect(ctx, x + 6 + sx + (row % 2) * 3, ry, 5, 2, p.roofLibHi);
    }
  }
  // Eave gold trim.
  rect(ctx, x + 2, y + 24, 60, 2, p.accentGold);

  // Arcane crystal spire on peak.
  rect(ctx, x + 27, y + 1, 10, 9, p.outline);
  rect(ctx, x + 28, y + 2, 8, 7, p.roofLibHi);
  const pulse = tick % 12 < 6 ? p.windowGlow : p.accentGold;
  rect(ctx, x + 30, y + 1, 4, 5, pulse);
  rect(ctx, x + 31, y, 2, 2, p.flowerA);

  // Arched wooden doorway (col 2..3 centered).
  rect(ctx, x + 25, y + 32, 14, 14, p.outline);
  rect(ctx, x + 26, y + 33, 12, 13, p.woodDark);
  rect(ctx, x + 27, y + 34, 10, 12, p.woodMid);
  rect(ctx, x + 30, y + 35, 4, 4, p.windowGlow);
  rect(ctx, x + 35, y + 40, 2, 2, p.accentGold);

  // Glowing arched windows.
  for (const wx of [x + 10, x + 46]) {
    rect(ctx, wx, y + 30, 8, 10, p.outline);
    rect(ctx, wx + 1, y + 31, 6, 8, p.windowGlow);
    rect(ctx, wx + 3, y + 31, 1, 8, p.woodDark);
    rect(ctx, wx + 1, y + 35, 6, 1, p.woodDark);
    rect(ctx, wx + 1, y + 31, 2, 2, p.flowerA);
  }
  // Stone doorstep connecting doorway to path.
  rect(ctx, x + 23, y + 46, 18, 2, p.cobbleDark);
  rect(ctx, x + 24, y + 46, 16, 1, p.cobbleLight);
  // Subtle sparkle beside crystal spire.
  if (tick % 8 < 5) {
    rect(ctx, x + 38, y + 2, 1, 3, p.flowerA);
    rect(ctx, x + 37, y + 3, 3, 1, p.flowerA);
  }
}

function drawGuildBoard(ctx: PixelRenderSurface, p: VillagePalette, pendingApprovals: number, tick: number): void {
  // Bounds: col 6..9, row 1..2 => x=96, y=16, w=64, h=32.
  const x = 96;
  const y = 16;
  ctx.globalAlpha = 0.25;
  rect(ctx, x + 6, y + 29, 52, 4, p.outline);
  ctx.globalAlpha = 1;

  // Support posts.
  rect(ctx, x + 8, y + 8, 5, 23, p.outline);
  rect(ctx, x + 9, y + 9, 3, 21, p.woodMid);
  rect(ctx, x + 51, y + 8, 5, 23, p.outline);
  rect(ctx, x + 52, y + 9, 3, 21, p.woodMid);

  // Notice board frame.
  rect(ctx, x + 6, y + 9, 52, 18, p.outline);
  rect(ctx, x + 7, y + 10, 50, 16, p.woodDark);
  rect(ctx, x + 9, y + 12, 46, 12, p.woodLight);

  // Pinned quest parchments.
  rect(ctx, x + 12, y + 14, 9, 8, p.wallBase);
  rect(ctx, x + 16, y + 13, 2, 2, p.roofForgeHi);
  rect(ctx, x + 14, y + 17, 5, 1, p.woodDark);
  rect(ctx, x + 14, y + 19, 4, 1, p.woodDark);

  rect(ctx, x + 25, y + 13, 12, 9, p.wallBase);
  rect(ctx, x + 30, y + 12, 2, 2, p.accentGold);
  rect(ctx, x + 27, y + 16, 8, 1, p.roofLib);
  rect(ctx, x + 27, y + 18, 6, 1, p.woodDark);

  rect(ctx, x + 41, y + 14, 11, 8, p.flowerA);
  rect(ctx, x + 46, y + 13, 2, 2, p.grassLight);
  rect(ctx, x + 43, y + 17, 7, 1, p.woodDark);

  // Pitched shingle awning roof.
  rect(ctx, x + 3, y + 2, 58, 9, p.outline);
  rect(ctx, x + 4, y + 3, 56, 7, p.roofForge);
  for (let sx = 6; sx < 56; sx += 8) {
    rect(ctx, x + sx, y + 4, 5, 2, p.roofForgeHi);
  }
  rect(ctx, x + 4, y + 9, 56, 1, p.accentGold);

  // Small cobble base apron grounding the kiosk posts.
  rect(ctx, x + 5, y + 30, 11, 2, p.cobbleDark);
  rect(ctx, x + 6, y + 30, 9, 1, p.cobbleLight);
  rect(ctx, x + 48, y + 30, 11, 2, p.cobbleDark);
  rect(ctx, x + 49, y + 30, 9, 1, p.cobbleLight);

  // Golden exclamation seal when approvals are pending (gently bobs, never vanishes).
  if (pendingApprovals > 0) {
    const bob = tick % 6 < 3 ? 0 : -1;
    rect(ctx, x + 28, y - 3 + bob, 8, 9, p.outline);
    rect(ctx, x + 29, y - 2 + bob, 6, 7, p.accentGold);
    rect(ctx, x + 31, y - 1 + bob, 2, 3, p.roofForge);
    rect(ctx, x + 31, y + 3 + bob, 2, 1, p.roofForge);
  }
}

function drawForgeArmory(ctx: PixelRenderSurface, p: VillagePalette, tick: number): void {
  // Bounds: col 11..14, row 0..2 => x=176, y=0, w=64, h=48.
  const x = 176;
  const y = 0;
  ctx.globalAlpha = 0.26;
  rect(ctx, x + 2, y + 45, 60, 5, p.outline);
  ctx.globalAlpha = 1;

  // Stone chimney + drifting smoke puffs.
  rect(ctx, x + 46, y + 1, 10, 15, p.outline);
  rect(ctx, x + 47, y + 2, 8, 13, p.cobbleBase);
  rect(ctx, x + 47, y + 2, 3, 12, p.cobbleLight);
  rect(ctx, x + 45, y + 1, 12, 3, p.cobbleDark);
  const puffY = (tick % 16) >> 2;
  ctx.globalAlpha = 0.72;
  rect(ctx, x + 49 + (puffY & 1), Math.max(0, y + 1 - puffY), 4, 2, p.flowerA);
  ctx.globalAlpha = 0.42;
  rect(ctx, x + 52, Math.max(0, y + 2 - ((puffY + 2) % 4)), 3, 2, p.cobbleLight);
  ctx.globalAlpha = 1;

  // Timber & stone walls.
  rect(ctx, x + 4, y + 24, 56, 22, p.outline);
  rect(ctx, x + 5, y + 25, 54, 20, p.wallBase);
  rect(ctx, x + 5, y + 39, 54, 6, p.cobbleBase);
  rect(ctx, x + 5, y + 25, 3, 20, p.woodDark);
  rect(ctx, x + 56, y + 25, 3, 20, p.woodDark);

  // Terracotta shingled roof.
  rect(ctx, x + 1, y + 12, 62, 15, p.outline);
  rect(ctx, x + 6, y + 6, 48, 9, p.outline);
  rect(ctx, x + 2, y + 13, 60, 13, p.roofForge);
  rect(ctx, x + 7, y + 7, 46, 7, p.roofForge);
  for (let row = 0; row < 4; row += 1) {
    const ry = y + 8 + row * 4;
    for (let sx = 0; sx < 48; sx += 8) {
      rect(ctx, x + 6 + sx + (row % 2) * 3, ry, 5, 2, p.roofForgeHi);
    }
  }
  rect(ctx, x + 2, y + 24, 60, 2, p.woodDark);

  // Glowing forge doorway + anvil sign.
  const forgeColor = tick % 6 < 3 ? p.accentGold : p.roofForgeHi;
  rect(ctx, x + 21, y + 31, 16, 15, p.outline);
  rect(ctx, x + 22, y + 32, 14, 14, p.woodDark);
  rect(ctx, x + 24, y + 34, 10, 12, p.roofForge);
  rect(ctx, x + 26, y + 37, 6, 8, forgeColor);

  // Warm forge window.
  rect(ctx, x + 43, y + 30, 8, 8, p.outline);
  rect(ctx, x + 44, y + 31, 6, 6, p.windowGlow);
  rect(ctx, x + 47, y + 31, 1, 6, p.woodDark);

  // Hanging anvil plaque.
  rect(ctx, x + 10, y + 27, 7, 6, p.outline);
  rect(ctx, x + 11, y + 28, 5, 4, p.accentGold);
  rect(ctx, x + 12, y + 30, 3, 1, p.outline);
  // Stone forge doorstep connecting to path.
  rect(ctx, x + 19, y + 46, 20, 2, p.cobbleDark);
  rect(ctx, x + 20, y + 46, 18, 1, p.cobbleLight);
}

function drawSanctumFountain(ctx: PixelRenderSurface, p: VillagePalette, tick: number): void {
  // Bounds: col 7..8, row 5 => x=112, y=80, w=32, h=16.
  const x = 112;
  const y = 80;
  ctx.globalAlpha = 0.25;
  rect(ctx, x + 1, y + 13, 30, 4, p.outline);
  ctx.globalAlpha = 1;

  // Stone basin.
  rect(ctx, x + 1, y + 2, 30, 13, p.outline);
  rect(ctx, x + 3, y + 1, 26, 14, p.outline);
  rect(ctx, x + 3, y + 3, 26, 10, p.cobbleBase);
  rect(ctx, x + 4, y + 2, 24, 3, p.cobbleLight);
  // Shimmering basin water.
  rect(ctx, x + 5, y + 5, 22, 7, p.waterDeep);
  rect(ctx, x + 6, y + 6, 20, 5, p.waterMid);
  // Central pedestal & animated 2-frame sparkling spray.
  rect(ctx, x + 13, y - 3, 6, 11, p.outline);
  rect(ctx, x + 14, y - 2, 4, 9, p.cobbleLight);
  if (tick % 4 < 2) {
    rect(ctx, x + 12, y - 4, 2, 4, p.waterFoam);
    rect(ctx, x + 18, y - 4, 2, 4, p.waterFoam);
    rect(ctx, x + 15, y - 6, 2, 3, p.flowerA);
    rect(ctx, x + 8, y + 8, 4, 1, p.waterFoam);
    rect(ctx, x + 20, y + 9, 4, 1, p.waterFoam);
  } else {
    rect(ctx, x + 11, y - 2, 2, 5, p.waterFoam);
    rect(ctx, x + 19, y - 2, 2, 5, p.waterFoam);
    rect(ctx, x + 14, y - 5, 4, 2, p.waterFoam);
    rect(ctx, x + 10, y + 9, 5, 1, p.waterFoam);
    rect(ctx, x + 18, y + 7, 4, 1, p.waterFoam);
  }
}

function drawCampfireHearth(ctx: PixelRenderSurface, p: VillagePalette, tick: number): void {
  // Bounds: col 2..3, row 7..8 => x=32, y=112, w=32, h=32.
  const x = 32;
  const y = 112;
  // Soft rounded dirt clearing under hearth.
  rect(ctx, x + 4, y + 3, 24, 26, p.pathEdge);
  rect(ctx, x + 2, y + 6, 28, 20, p.pathEdge);
  rect(ctx, x + 5, y + 4, 22, 24, p.pathBase);
  rect(ctx, x + 3, y + 7, 26, 18, p.pathBase);
  // Warm stepped rounded firelight glow on clearing.
  ctx.globalAlpha = 0.16;
  rect(ctx, x + 4, y + 8, 24, 16, p.accentGold);
  rect(ctx, x + 7, y + 5, 18, 22, p.accentGold);
  ctx.globalAlpha = 1;

  // Rounded log benches flanking fire.
  rect(ctx, x + 4, y + 6, 24, 5, p.outline);
  rect(ctx, x + 3, y + 7, 26, 3, p.outline);
  rect(ctx, x + 4, y + 7, 24, 3, p.woodMid);
  rect(ctx, x + 6, y + 7, 19, 1, p.woodLight);

  rect(ctx, x + 5, y + 23, 22, 5, p.outline);
  rect(ctx, x + 4, y + 24, 24, 3, p.outline);
  rect(ctx, x + 5, y + 24, 22, 3, p.woodMid);
  rect(ctx, x + 7, y + 24, 17, 1, p.woodLight);

  // Stone fire ring.
  rect(ctx, x + 10, y + 12, 12, 9, p.outline);
  rect(ctx, x + 9, y + 13, 14, 7, p.outline);
  rect(ctx, x + 10, y + 13, 12, 7, p.cobbleBase);
  rect(ctx, x + 12, y + 14, 8, 5, p.woodDark);

  // Animated 2-frame flickering flame.
  const alt = tick % 4 < 2;
  rect(ctx, x + 12, y + (alt ? 11 : 12), 8, alt ? 7 : 6, p.roofForge);
  rect(ctx, x + 13, y + (alt ? 9 : 10), 6, alt ? 7 : 6, p.roofForgeHi);
  rect(ctx, x + 14, y + (alt ? 11 : 12), 4, 4, p.accentGold);
  rect(ctx, x + (alt ? 15 : 14), y + 8, 2, 2, p.flowerA);
}

function drawRoundedGlow(ctx: PixelRenderSurface, cx: number, cy: number, color: string, strength: number): void {
  ctx.globalAlpha = strength * 0.4;
  rect(ctx, cx - 7, cy - 5, 15, 11, color);
  rect(ctx, cx - 5, cy - 7, 11, 15, color);
  ctx.globalAlpha = strength * 0.7;
  rect(ctx, cx - 5, cy - 4, 11, 9, color);
  rect(ctx, cx - 4, cy - 5, 9, 11, color);
  ctx.globalAlpha = strength;
  rect(ctx, cx - 3, cy - 3, 7, 7, color);
  ctx.globalAlpha = 1;
}

function drawLanternsAndFireflies(
  ctx: PixelRenderSurface,
  timeOfDay: VillageTimeOfDay,
  tick: number,
  p: VillagePalette,
): void {
  const lanterns: ReadonlyArray<readonly [number, number]> = [
    [60, 48],
    [172, 48],
    [88, 78],
    [162, 78],
  ];
  const glowing = timeOfDay === VillageTimeOfDay.Dusk || timeOfDay === VillageTimeOfDay.Starlight;

  for (const [lx, ly] of lanterns) {
    if (glowing) {
      drawRoundedGlow(ctx, lx + 1, ly + 1, p.accentGold, timeOfDay === VillageTimeOfDay.Starlight ? 0.24 : 0.16);
    }
    rect(ctx, lx + 1, ly + 2, 2, 8, p.outline);
    rect(ctx, lx, ly - 1, 4, 5, p.outline);
    rect(ctx, lx + 1, ly, 2, 3, glowing ? p.accentGold : p.windowGlow);
  }

  // Drifting fireflies (Dusk/Starlight) or sunlit petals/butterflies (Dawn/Day).
  const motes: ReadonlyArray<readonly [number, number, number]> = [
    [28, 66, 0],
    [82, 54, 3],
    [148, 60, 6],
    [214, 72, 9],
    [194, 128, 12],
    [72, 134, 5],
  ];
  for (const [mx, my, phase] of motes) {
    const t = tick + phase;
    const dx = Math.round(Math.sin(t * 0.22) * 5);
    const dy = Math.round(Math.cos(t * 0.19) * 3);
    if (glowing) {
      ctx.globalAlpha = t % 10 < 6 ? 0.9 : 0.35;
      rect(ctx, mx + dx, my + dy, 2, 2, p.accentGold);
      ctx.globalAlpha = 1;
    } else {
      ctx.globalAlpha = 0.85;
      rect(ctx, mx + dx, my + dy, 2, 1, phase % 2 === 0 ? p.flowerA : p.flowerB);
      ctx.globalAlpha = 1;
    }
  }
}

function drawHoverBrackets(ctx: PixelRenderSurface, landmark: VillageLandmark, tick: number, p: VillagePalette): void {
  const pulse = tick % 6 < 3 ? 0 : 1;
  const x = landmark.bounds.col * VILLAGE_TILE_SIZE - pulse;
  const y = landmark.bounds.row * VILLAGE_TILE_SIZE - pulse;
  const w = landmark.bounds.w * VILLAGE_TILE_SIZE + pulse * 2;
  const h = landmark.bounds.h * VILLAGE_TILE_SIZE + pulse * 2;
  const c = p.accentGold;
  const arm = 5;

  // Crisp corner L-brackets clamped inside canvas bounds.
  const x0 = Math.max(0, x);
  const y0 = Math.max(0, y);
  const x1 = Math.min(VILLAGE_WIDTH - 1, x + w - 1);
  const y1 = Math.min(VILLAGE_HEIGHT - 1, y + h - 1);

  rect(ctx, x0, y0, arm, 2, c);
  rect(ctx, x0, y0, 2, arm, c);
  rect(ctx, x1 - arm + 1, y0, arm, 2, c);
  rect(ctx, x1 - 1, y0, 2, arm, c);
  rect(ctx, x0, y1 - 1, arm, 2, c);
  rect(ctx, x0, y1 - arm + 1, 2, arm, c);
  rect(ctx, x1 - arm + 1, y1 - 1, arm, 2, c);
  rect(ctx, x1 - 1, y1 - arm + 1, 2, arm, c);
}

function emoteForState(state: CompanionState, pendingApprovals: number): VillageEmote {
  if (state === CompanionState.Alert || pendingApprovals > 0) {
    return VillageEmote.Alert;
  }
  if (state === CompanionState.Listening) {
    return VillageEmote.Listen;
  }
  if (state === CompanionState.Thinking) {
    return VillageEmote.Think;
  }
  if (state === CompanionState.Speaking) {
    return VillageEmote.Speak;
  }
  return VillageEmote.None;
}

export function renderVillageFrame(ctx: PixelRenderSurface, params: RenderVillageParams): void {
  const { palette, timeOfDay, agent, companionState, tick, hoveredLandmark, pendingApprovals, rms } = params;
  ctx.imageSmoothingEnabled = false;
  ctx.globalAlpha = 1;
  ctx.clearRect(0, 0, VILLAGE_WIDTH, VILLAGE_HEIGHT);

  // Layer 1: Ground tiles (grass, paths, cobble plaza, water, bridge).
  for (let row = 0; row < VILLAGE_ROWS; row += 1) {
    for (let col = 0; col < VILLAGE_COLS; col += 1) {
      const tile = getTileAt(col, row) ?? VillageTileKind.Grass;
      const tx = col * VILLAGE_TILE_SIZE;
      const ty = row * VILLAGE_TILE_SIZE;
      switch (tile) {
        case VillageTileKind.Path:
          drawPathTile(ctx, tx, ty, col, row, palette);
          break;
        case VillageTileKind.Cobble:
          drawCobbleTile(ctx, tx, ty, col, row, palette);
          break;
        case VillageTileKind.Water:
          drawWaterTile(ctx, tx, ty, col, row, tick, palette);
          break;
        case VillageTileKind.Bridge:
          drawBridgeTile(ctx, tx, ty, palette);
          break;
        default:
          drawGrassTile(
            ctx,
            tx,
            ty,
            col,
            row,
            tile === VillageTileKind.GrassLush || tile === VillageTileKind.GrassFlower
              ? tile
              : VillageTileKind.Grass,
            palette,
          );
          break;
      }
    }
  }

  // Layer 2: Upper buildings, Guild Board, and trees above Seraph's feet.
  drawArcaneLibrary(ctx, palette, tick);
  drawGuildBoard(ctx, palette, pendingApprovals, tick);
  drawForgeArmory(ctx, palette, tick);

  for (let row = 0; row < VILLAGE_ROWS; row += 1) {
    for (let col = 0; col < VILLAGE_COLS; col += 1) {
      const tile = getTileAt(col, row);
      const tx = col * VILLAGE_TILE_SIZE;
      const ty = row * VILLAGE_TILE_SIZE;
      if (tile === VillageTileKind.Fence) {
        drawFenceTile(ctx, tx, ty, palette);
      } else if (tile === VillageTileKind.Tree && row < 6) {
        drawTreeTile(ctx, tx, ty, palette);
      } else if (tile === VillageTileKind.Pine && row < 6) {
        drawPineTile(ctx, tx, ty, palette);
      }
    }
  }

  // Layer 3: Depth-sorted mid-ground objects (fountain, hearth, Seraph).
  const seraphFeetY = agent.pxY + 14;
  const drawables: Array<{ sortY: number; draw: () => void }> = [
    { sortY: 94, draw: () => drawSanctumFountain(ctx, palette, tick) },
    { sortY: 138, draw: () => drawCampfireHearth(ctx, palette, tick) },
    {
      sortY: seraphFeetY,
      draw: () => {
        const lift =
          (companionState === CompanionState.Listening || companionState === CompanionState.Speaking) && rms > 0.25
            ? -1
            : 0;
        drawSeraphSprite(ctx, agent.pxX, agent.pxY + lift, agent.facing, agent.moving, agent.walkPhase, palette);
        const emote = emoteForState(companionState, pendingApprovals);
        drawEmoteSprite(ctx, emote, agent.pxX, agent.pxY + lift, tick, palette);
      },
    },
  ];
  drawables.sort((a, b) => a.sortY - b.sortY);
  for (const item of drawables) {
    item.draw();
  }

  // Layer 4: Foreground framing trees along bottom edge.
  for (let row = 6; row < VILLAGE_ROWS; row += 1) {
    for (let col = 0; col < VILLAGE_COLS; col += 1) {
      const tile = getTileAt(col, row);
      const tx = col * VILLAGE_TILE_SIZE;
      const ty = row * VILLAGE_TILE_SIZE;
      if (tile === VillageTileKind.Tree) {
        drawTreeTile(ctx, tx, ty, palette);
      } else if (tile === VillageTileKind.Pine) {
        drawPineTile(ctx, tx, ty, palette);
      }
    }
  }

  // Layer 5: Warm lanterns, fireflies / petals, and landmark hover brackets.
  drawLanternsAndFireflies(ctx, timeOfDay, tick, palette);
  if (hoveredLandmark !== null) {
    drawHoverBrackets(ctx, getLandmarkById(hoveredLandmark), tick, palette);
  }
}

export function getVillageCaption(
  agent: VillageAgentState,
  hoveredLandmark: VillageLandmarkId | null,
  companionState: CompanionState,
  pendingApprovals: number,
): string {
  if (hoveredLandmark !== null) {
    const lm = getLandmarkById(hoveredLandmark);
    return `${lm.label} — ${lm.hint}`;
  }
  const target = getLandmarkById(agent.targetLandmark);
  if (pendingApprovals > 0 || companionState === CompanionState.Alert) {
    return `${pendingApprovals > 0 ? `${pendingApprovals} pending` : "Needs you"} · ${target.label}`;
  }
  if (companionState === CompanionState.Thinking) {
    return `Thinking · ${target.label}`;
  }
  if (companionState === CompanionState.Listening) {
    return "Listening · Sanctum";
  }
  if (companionState === CompanionState.Speaking) {
    return "Speaking · Sanctum";
  }
  return agent.moving ? `Strolling → ${target.label}` : `Resting · ${target.label}`;
}

export { VILLAGE_LANDMARKS, isTileWalkable };

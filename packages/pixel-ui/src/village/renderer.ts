import { CompanionState } from "../types";
import { getLandmarkById, isTileWalkable, VILLAGE_FX_ANCHORS, VILLAGE_LANDMARKS } from "./map";
import { drawEmoteSprite } from "./sprites";
import {
  VILLAGE_HEIGHT,
  VILLAGE_TILE_SIZE,
  VILLAGE_WIDTH,
  VillageActivityKind,
  VillageEmote,
  VillageLandmarkId,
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
  activityKind?: VillageActivityKind;
  tick: number;
  hoveredLandmark: VillageLandmarkId | null;
  pendingApprovals: number;
  rms: number;
}

function px(n: number): number {
  return Math.floor(n);
}

function rect(
  ctx: PixelRenderSurface,
  x: number,
  y: number,
  w: number,
  h: number,
  color: string,
  alpha = 1,
): void {
  ctx.globalAlpha = alpha;
  ctx.fillStyle = color;
  ctx.fillRect(px(x), px(y), px(w), px(h));
  ctx.globalAlpha = 1;
}

function drawMoodWash(ctx: PixelRenderSurface, timeOfDay: VillageTimeOfDay): void {
  if (timeOfDay === VillageTimeOfDay.Dawn) {
    rect(ctx, 0, 0, VILLAGE_WIDTH, VILLAGE_HEIGHT, "rgba(255, 200, 130, 0.08)");
  } else if (timeOfDay === VillageTimeOfDay.Dusk) {
    rect(ctx, 0, 0, VILLAGE_WIDTH, VILLAGE_HEIGHT, "rgba(235, 135, 80, 0.13)");
  }
}

/** Crisp animated fountain spray droplets & basin shimmer anchored to VILLAGE_FX_ANCHORS. */
function drawFountainEffects(
  ctx: PixelRenderSurface,
  tick: number,
  p: VillagePalette,
  companionState: CompanionState,
): void {
  const { cx, cy } = VILLAGE_FX_ANCHORS.fountain;
  const phase = tick % 4;
  if (phase === 0 || phase === 2) {
    rect(ctx, cx - 1, cy - 6, 2, 2, p.waterFoam, 0.9);
    rect(ctx, cx - 5, cy - 3, 1, 2, p.waterFoam, 0.85);
    rect(ctx, cx + 4, cy - 3, 1, 2, p.waterFoam, 0.85);
    rect(ctx, cx - 3, cy + 1, 2, 1, p.waterFoam, 0.8);
    rect(ctx, cx + 2, cy + 1, 2, 1, p.waterFoam, 0.8);
  } else {
    rect(ctx, cx - 1, cy - 7, 2, 2, p.waterFoam, 0.95);
    rect(ctx, cx - 6, cy - 1, 1, 2, p.waterFoam, 0.85);
    rect(ctx, cx + 5, cy - 1, 1, 2, p.waterFoam, 0.85);
    rect(ctx, cx - 2, cy + 3, 3, 1, p.waterFoam, 0.75);
  }
  const gx = cx - 8 + ((tick * 3) % 14);
  const gy = cy + 3 + (tick % 3) * 2;
  rect(ctx, gx, gy, 3, 1, p.waterFoam, 0.8);
  rect(ctx, cx + 6 - ((tick * 2) % 13), cy + 7 - (tick % 2) * 2, 2, 1, p.waterFoam, 0.75);
  if (
    (companionState === CompanionState.Listening || companionState === CompanionState.Speaking)
    && phase % 2 === 0
  ) {
    rect(ctx, cx - 7 + phase * 3, cy + 6, 1, 1, p.accentGold, 0.75);
  }
}

/** Crisp flickering campfire tips & rising embers anchored to VILLAGE_FX_ANCHORS. */
function drawCampfireEffects(
  ctx: PixelRenderSurface,
  tick: number,
  p: VillagePalette,
  timeOfDay: VillageTimeOfDay,
): void {
  const f = tick % 6;
  const { cx: baseX, cy: baseY } = VILLAGE_FX_ANCHORS.campfire;
  if (timeOfDay === VillageTimeOfDay.Starlight || timeOfDay === VillageTimeOfDay.Dusk) {
    rect(ctx, baseX - 9, baseY - 2, 18, 12, p.windowGlow, 0.1 + (f % 2) * 0.04);
  }
  const tipOffset = f % 3 === 0 ? -1 : f % 3 === 1 ? 0 : 1;
  rect(ctx, baseX - 1 + tipOffset, baseY - 8 - (f % 2), 2, 3, p.accentGold, 0.95);
  rect(ctx, baseX - 3, baseY - 4 - (f % 2), 2, 2, p.roofForgeHi, 0.85);
  rect(ctx, baseX + 2, baseY - 5 + (f % 2), 2, 2, p.roofForgeHi, 0.85);
  for (let i = 0; i < 4; i += 1) {
    const progress = (tick + i * 5) % 18;
    const ex = baseX - 4 + ((i * 5 + Math.floor(progress / 3)) % 9);
    const ey = baseY - 5 - progress;
    if (ey >= Math.max(1, baseY - 20) && progress < 15) {
      const color = i % 2 === 0 ? p.accentGold : p.roofForgeHi;
      rect(ctx, ex, ey, 1, 1, color, progress > 10 ? 0.55 : 0.95);
    }
  }
}

/** Slow-rising pixel chimney smoke wisps above forge chimney anchor. */
function drawForgeSmoke(ctx: PixelRenderSurface, tick: number, p: VillagePalette, activeForge: boolean): void {
  const { x: chimneyX, y: chimneyY } = VILLAGE_FX_ANCHORS.forgeChimney;
  const count = activeForge ? 4 : 3;
  for (let i = 0; i < count; i += 1) {
    const life = (tick + i * 7) % 24;
    const sy = chimneyY - Math.floor(life * 0.65);
    const sx = chimneyX + Math.floor(life / 5) + (i % 2 === 0 ? 0 : 2);
    if (sy >= 1) {
      const alpha = life < 6 ? 0.5 : life < 16 ? 0.35 : 0.18;
      const size = life > 10 ? 3 : 2;
      rect(ctx, sx, sy, size, size, activeForge ? p.accentGold : p.wallBase, activeForge && i === 0 ? 0.55 : alpha);
    }
  }
}

/** Crisp horizontal scrolling whitewater crests across stream anchors. */
function drawStreamRipples(ctx: PixelRenderSurface, tick: number, p: VillagePalette): void {
  const drift = tick % 16;
  for (const r of VILLAGE_FX_ANCHORS.streamRows) {
    if (r.span <= 0) continue;
    const xEnd = r.xMin + r.span;
    const rx = r.xMin + ((drift + r.offset) % r.span);
    const len = Math.max(1, Math.min(4, xEnd - rx));
    rect(ctx, rx, r.y, len, 1, p.waterFoam, 0.85);
    const rx2 = r.xMin + ((drift + r.offset + Math.floor(r.span / 2)) % r.span);
    const len2 = Math.max(1, Math.min(2, xEnd - rx2));
    rect(ctx, rx2, r.y + 1, len2, 1, p.waterFoam, 0.6);
  }
}

/** Six calm deterministic pixel particles (fireflies in dusk/starlight, sunlit motes in day/dawn). */
function drawAmbientParticles(
  ctx: PixelRenderSurface,
  timeOfDay: VillageTimeOfDay,
  tick: number,
  p: VillagePalette,
): void {
  const isNight = timeOfDay === VillageTimeOfDay.Starlight || timeOfDay === VillageTimeOfDay.Dusk;
  const color = isNight ? p.accentGold : p.wallBase;
  for (let i = 0; i < VILLAGE_FX_ANCHORS.ambientSeeds.length; i += 1) {
    const s = VILLAGE_FX_ANCHORS.ambientSeeds[i];
    const cycle = (tick + s.phase) % 24;
    const ox = cycle < 12 ? Math.floor((cycle / 12) * s.dx) : Math.floor(((24 - cycle) / 12) * s.dx);
    const oy = ((tick + s.phase * 2) % 16) < 8 ? Math.floor(((tick + s.phase) % 8) / 3) : -Math.floor(((tick + s.phase) % 8) / 4);
    const blink = isNight ? (cycle % 10 < 7 ? 0.9 : 0.25) : 0.5;
    rect(ctx, s.x + ox, s.y + oy, 1, 1, color, blink);
    if (isNight && cycle % 10 < 5) {
      rect(ctx, s.x + ox - 1, s.y + oy, 3, 1, p.windowGlow, 0.22);
      rect(ctx, s.x + ox, s.y + oy - 1, 1, 3, p.windowGlow, 0.22);
    }
  }
}

/** Bobbing pixel `!` alert beacon above Guild Board when approvals wait. */
function drawGuildAlertBeacon(ctx: PixelRenderSurface, pendingApprovals: number, tick: number, p: VillagePalette): void {
  if (pendingApprovals <= 0) {
    return;
  }
  const bx = VILLAGE_FX_ANCHORS.guildAlert.x;
  const by = VILLAGE_FX_ANCHORS.guildAlert.y + (tick % 8 < 4 ? -1 : 0);
  rect(ctx, bx, by, 7, 9, p.outline, 0.95);
  rect(ctx, bx + 1, by + 1, 5, 7, p.roofForgeHi, 1);
  rect(ctx, bx + 3, by + 2, 1, 3, p.accentGold, 1);
  rect(ctx, bx + 3, by + 6, 1, 1, p.accentGold, 1);
}

/** Crisp GBA 4-corner gold reticle framing the hovered landmark. */
function drawHoverBrackets(ctx: PixelRenderSurface, lm: VillageLandmark, tick: number, p: VillagePalette): void {
  const pulse = tick % 6 < 3 ? 0 : 1;
  const x0 = Math.max(1, lm.bounds.col * VILLAGE_TILE_SIZE - pulse);
  const y0 = Math.max(1, lm.bounds.row * VILLAGE_TILE_SIZE - pulse);
  const x1 = Math.min(VILLAGE_WIDTH - 2, (lm.bounds.col + lm.bounds.w) * VILLAGE_TILE_SIZE - 1 + pulse);
  const y1 = Math.min(VILLAGE_HEIGHT - 2, (lm.bounds.row + lm.bounds.h) * VILLAGE_TILE_SIZE - 1 + pulse);
  const arm = 5;
  const c = p.accentGold;
  const o = p.outline;

  // Outer shadow contrast stroke then crisp gold bracket.
  rect(ctx, x0 - 1, y0 - 1, arm + 2, 3, o, 0.7);
  rect(ctx, x0 - 1, y0 - 1, 3, arm + 2, o, 0.7);
  rect(ctx, x1 - arm, y0 - 1, arm + 2, 3, o, 0.7);
  rect(ctx, x1 - 1, y0 - 1, 3, arm + 2, o, 0.7);
  rect(ctx, x0 - 1, y1 - 1, arm + 2, 3, o, 0.7);
  rect(ctx, x0 - 1, y1 - arm, 3, arm + 2, o, 0.7);
  rect(ctx, x1 - arm, y1 - 1, arm + 2, 3, o, 0.7);
  rect(ctx, x1 - 1, y1 - arm, 3, arm + 2, o, 0.7);

  rect(ctx, x0, y0, arm, 2, c);
  rect(ctx, x0, y0, 2, arm, c);
  rect(ctx, x1 - arm + 1, y0, arm, 2, c);
  rect(ctx, x1 - 1, y0, 2, arm, c);
  rect(ctx, x0, y1 - 1, arm, 2, c);
  rect(ctx, x0, y1 - arm + 1, 2, arm, c);
  rect(ctx, x1 - arm + 1, y1 - 1, arm, 2, c);
  rect(ctx, x1 - 1, y1 - arm + 1, 2, arm, c);
}

function emoteForState(
  state: CompanionState,
  pendingApprovals: number,
  activityKind: VillageActivityKind,
): VillageEmote {
  if (state === CompanionState.Alert || pendingApprovals > 0) {
    return VillageEmote.Alert;
  }
  if (activityKind === VillageActivityKind.ToolForge) {
    return VillageEmote.Think;
  }
  if (activityKind === VillageActivityKind.MemoryArchive || state === CompanionState.Thinking) {
    return VillageEmote.Think;
  }
  if (state === CompanionState.Listening) {
    return VillageEmote.Listen;
  }
  if (state === CompanionState.Speaking) {
    return VillageEmote.Speak;
  }
  return VillageEmote.None;
}

export function renderVillageFrame(ctx: PixelRenderSurface, params: RenderVillageParams): void {
  const {
    palette,
    timeOfDay,
    agent,
    companionState,
    activityKind = VillageActivityKind.None,
    tick,
    hoveredLandmark,
    pendingApprovals,
    rms,
  } = params;

  ctx.imageSmoothingEnabled = false;
  ctx.globalAlpha = 1;
  ctx.clearRect(0, 0, VILLAGE_WIDTH, VILLAGE_HEIGHT);

  drawMoodWash(ctx, timeOfDay);
  drawStreamRipples(ctx, tick, palette);
  drawFountainEffects(ctx, tick, palette, companionState);
  drawCampfireEffects(ctx, tick, palette, timeOfDay);
  drawForgeSmoke(ctx, tick, palette, activityKind === VillageActivityKind.ToolForge);
  drawGuildAlertBeacon(ctx, pendingApprovals, tick, palette);

  const lift =
    (companionState === CompanionState.Listening || companionState === CompanionState.Speaking) && rms > 0.25
      ? -2
      : 0;
  // Soft ground shadow anchored underneath the Option C DOM <img> sprite.
  const footCx = agent.pxX + VILLAGE_TILE_SIZE / 2;
  const footCy = agent.pxY + VILLAGE_TILE_SIZE - 4;
  rect(ctx, footCx - 12, footCy - 2, 24, 6, palette.outline, 0.28);
  rect(ctx, footCx - 9, footCy - 3, 18, 8, palette.outline, 0.2);

  const emote = emoteForState(companionState, pendingApprovals, activityKind);
  drawEmoteSprite(ctx, emote, agent.pxX + 4, agent.pxY - 22 + lift, tick, palette);

  drawAmbientParticles(ctx, timeOfDay, tick, palette);

  if (hoveredLandmark !== null) {
    drawHoverBrackets(ctx, getLandmarkById(hoveredLandmark), tick, palette);
  }
}

export function getVillageCaption(
  agent: VillageAgentState,
  hoveredLandmark: VillageLandmarkId | null,
  companionState: CompanionState,
  pendingApprovals: number,
  activityKind: VillageActivityKind = VillageActivityKind.None,
  manualStrolling = false,
): string {
  if (hoveredLandmark !== null) {
    const lm = getLandmarkById(hoveredLandmark);
    return `${lm.label} — ${lm.hint}`;
  }
  const target = getLandmarkById(agent.targetLandmark);
  if (pendingApprovals > 0 || companionState === CompanionState.Alert) {
    return `${pendingApprovals > 0 ? `${pendingApprovals} pending` : "Needs you"} · ${target.label}`;
  }
  if (activityKind === VillageActivityKind.ToolForge) {
    return "Forging · Forge & Armory";
  }
  if (activityKind === VillageActivityKind.MemoryArchive) {
    return "Searching · Arcane Library";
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
  if (activityKind === VillageActivityKind.CoachHearth) {
    return "Check-in ready · Coach Hearth";
  }
  if (manualStrolling && agent.moving) {
    return "Strolling across the glade";
  }
  return agent.moving ? `Strolling → ${target.label}` : `Resting · ${target.label}`;
}

export { VILLAGE_LANDMARKS, isTileWalkable };

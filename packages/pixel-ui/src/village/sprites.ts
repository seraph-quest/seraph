import { VillageEmote, type PixelRenderSurface, type VillagePalette } from "./types";

function fillPx(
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
  ctx.fillRect(Math.floor(x), Math.floor(y), Math.floor(w), Math.floor(h));
  ctx.globalAlpha = 1;
}

/** Crisp floating pixel emote bubble above the Option C Seraph sprite. */
export function drawEmoteSprite(
  ctx: PixelRenderSurface,
  emote: VillageEmote,
  pxX: number,
  pxY: number,
  tick: number,
  palette: VillagePalette,
): void {
  if (emote === VillageEmote.None) {
    return;
  }
  const bob = tick % 6 < 3 ? 0 : -2;
  const bx = pxX + 2;
  const by = pxY - 14 + bob;
  const bubbleBg = palette.wallBase;
  const border = palette.outline;

  fillPx(ctx, bx + 1, by, 10, 1, border);
  fillPx(ctx, bx, by + 1, 12, 8, border);
  fillPx(ctx, bx + 1, by + 1, 10, 8, bubbleBg);
  fillPx(ctx, bx + 5, by + 9, 2, 2, border);
  fillPx(ctx, bx + 5, by + 9, 1, 1, bubbleBg);

  if (emote === VillageEmote.Alert) {
    fillPx(ctx, bx + 5, by + 2, 2, 4, palette.roofForge);
    fillPx(ctx, bx + 5, by + 7, 2, 1, palette.roofForge);
  } else if (emote === VillageEmote.Think) {
    const lit = Math.floor(tick / 3) % 3;
    fillPx(ctx, bx + 2, by + 4, 2, 2, lit === 0 ? palette.accentGold : palette.robeLight);
    fillPx(ctx, bx + 5, by + 4, 2, 2, lit === 1 ? palette.accentGold : palette.robeLight);
    fillPx(ctx, bx + 8, by + 4, 2, 2, lit === 2 ? palette.accentGold : palette.robeLight);
  } else if (emote === VillageEmote.Listen) {
    const h = tick % 2 === 0 ? 4 : 6;
    fillPx(ctx, bx + 2, by + 5 - Math.floor(h / 2), 2, h, palette.waterMid);
    fillPx(ctx, bx + 5, by + 2, 2, 6, palette.accentGold);
    fillPx(ctx, bx + 8, by + 5 - Math.floor(h / 2), 2, h, palette.waterMid);
  } else if (emote === VillageEmote.Speak) {
    fillPx(ctx, bx + 3, by + 3, 2, 4, palette.accentGold);
    fillPx(ctx, bx + 6, by + 2, 1, 6, palette.robeMid);
    fillPx(ctx, bx + 8, by + 3, 1, 4, palette.robeLight);
  }
}

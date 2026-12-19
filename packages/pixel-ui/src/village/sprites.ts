import {
  VillageEmote,
  VillageFacing,
  type PixelRenderSurface,
  type VillagePalette,
} from "./types";

/**
 * Hand-crafted indexed-palette ASCII pixel sprites.
 * Color legend:
 *  `.` transparent
 *  `o` outline
 *  `d` robeDark
 *  `m` robeMid
 *  `l` robeLight
 *  `g` accentGold
 *  `e` eyeGlow (vivid emerald eyes & brooch)
 *  `w` windowGlow
 *  `k` wallBase
 *  `r` roofForgeHi
 */

const SERAPH_DOWN_IDLE: ReadonlyArray<string> = [
  ".......ooo......",
  "......ollmmo....",
  ".....ollmgmmo...",
  "....ommlmmgmmo..",
  "...ommmggggmmo..",
  "..ommdoooodmmo..",
  "..omdoooooodmo..",
  "..omdoeooeodmo..",
  "..omdoooooodmo..",
  "...omdggegdmo...",
  "..ommddgeddmmo..",
  ".ommlmdedddmlmo.",
  ".omlmmddddmmlmo.",
  ".odmmmggggmmmdo.",
  "..odmmmmmmmmmdo.",
  "...oood...dooo..",
];

const SERAPH_DOWN_STEP_A: ReadonlyArray<string> = [
  ".......ooo......",
  "......ollmmo....",
  ".....ollmgmmo...",
  "....ommlmmgmmo..",
  "...ommmggggmmo..",
  "..ommdoooodmmo..",
  "..omdoooooodmo..",
  "..omdoeooeodmo..",
  "..omdoooooodmo..",
  "...omdggegdmo...",
  "..ommddgeddmmo..",
  ".ommlmdedddmlmo.",
  "..odmmddddmmmo..",
  "..ooodmggmmdoo..",
  "..oo..o..oodo...",
  "..........oo....",
];

const SERAPH_DOWN_STEP_B: ReadonlyArray<string> = [
  ".......ooo......",
  "......ollmmo....",
  ".....ollmgmmo...",
  "....ommlmmgmmo..",
  "...ommmggggmmo..",
  "..ommdoooodmmo..",
  "..omdoooooodmo..",
  "..omdoeooeodmo..",
  "..omdoooooodmo..",
  "...omdggegdmo...",
  "..ommddgeddmmo..",
  ".ommlmdedddmlmo.",
  "..ommmddddmmdo..",
  "..oodmmggmdooo..",
  "...odoo..o..oo..",
  "....oo..........",
];

const SERAPH_UP_IDLE: ReadonlyArray<string> = [
  ".......ooo......",
  "......ollmmo....",
  ".....ollmmmmo...",
  "....ommlmmmmmo..",
  "...ommmmmmmmmo..",
  "..ommmmmmmmmmo..",
  "..ommmmggmmmmo..",
  "..odmmggggmmdo..",
  "..odmmmggmmmdo..",
  "...odmmmmmmmdo..",
  "..ommmmmmmmmmo..",
  ".omlmmmmmmmmlmo.",
  ".omlmmddddmmlmo.",
  ".odmmmggggmmmdo.",
  "..odmmmmmmmmmdo.",
  "...oood...dooo..",
];

const SERAPH_UP_STEP: ReadonlyArray<string> = [
  ".......ooo......",
  "......ollmmo....",
  ".....ollmmmmo...",
  "....ommlmmmmmo..",
  "...ommmmmmmmmo..",
  "..ommmmmmmmmmo..",
  "..ommmmggmmmmo..",
  "..odmmggggmmdo..",
  "..odmmmggmmmdo..",
  "...odmmmmmmmdo..",
  "..ommmmmmmmmmo..",
  ".omlmmmmmmmmlmo.",
  "..odmmddddmmmo..",
  "..ooodmggmmdoo..",
  "..oo..o..oodo...",
  "..........oo....",
];

const SERAPH_RIGHT_IDLE: ReadonlyArray<string> = [
  "......ooo.......",
  ".....ollmmo.....",
  "....ollmgmmo....",
  "...ommlmmgmmo...",
  "...ommmggggmo...",
  "..ommmmdooomo...",
  "..ommmmdooodo...",
  "..ommmmdooeoo...",
  "..ommmmdooood...",
  "...ommmgggego...",
  "..ommmdoodmmo...",
  "..omlmmdddmlmo..",
  "..omlmmddmmlmo..",
  "..odmmmgggmmdo..",
  "...odmmmmmmdo...",
  "...oood..dooo...",
];

const SERAPH_RIGHT_STEP: ReadonlyArray<string> = [
  "......ooo.......",
  ".....ollmmo.....",
  "....ollmgmmo....",
  "...ommlmmgmmo...",
  "...ommmggggmo...",
  "..ommmmdooomo...",
  "..ommmmdooodo...",
  "..ommmmdooeoo...",
  "..ommmmdooood...",
  "...ommmgggego...",
  "..ommmdoodmmo...",
  ".ommlmmdddmlmo..",
  "..omlmmddmmlmo..",
  "..odmmmgggmmdo..",
  "..oo.oo..oodo...",
  "..........oo....",
];

const EMOTE_LISTEN: ReadonlyArray<string> = [
  ".oooooo.",
  "okkkkkko",
  "okwkwwko",
  "okwkwkko",
  "okwkwwko",
  "okkkkkko",
  ".oo.ooo.",
  "...o....",
];

const EMOTE_THINK: ReadonlyArray<string> = [
  "...oo...",
  "..oggo..",
  ".oggggo.",
  "oggggggo",
  ".oggggo.",
  "..oggo..",
  ".oo..oo.",
  "..o.....",
];

const EMOTE_SPEAK: ReadonlyArray<string> = [
  ".oooooo.",
  "okkkkkko",
  "okwkwkwo",
  "okkkkkko",
  "okkkkkko",
  ".oo.ooo.",
  "..oo....",
  "........",
];

const EMOTE_ALERT: ReadonlyArray<string> = [
  "..oooo..",
  ".orrrro.",
  ".orgoro.",
  ".orgoro.",
  ".orrrro.",
  ".orgoro.",
  "..oooo..",
  "........",
];

function colorForToken(ch: string, palette: VillagePalette): string | null {
  switch (ch) {
    case "o":
      return palette.outline;
    case "d":
      return palette.robeDark;
    case "m":
      return palette.robeMid;
    case "l":
      return palette.robeLight;
    case "g":
      return palette.accentGold;
    case "e":
      return palette.eyeGlow;
    case "w":
      return palette.windowGlow;
    case "k":
      return palette.wallBase;
    case "r":
      return palette.roofForgeHi;
    default:
      return null;
  }
}

export function drawAsciiSprite(
  ctx: PixelRenderSurface,
  rows: ReadonlyArray<string>,
  originX: number,
  originY: number,
  palette: VillagePalette,
  flipX = false,
): void {
  const ox = Math.floor(originX);
  const oy = Math.floor(originY);
  for (let y = 0; y < rows.length; y += 1) {
    const line = rows[y];
    const w = line.length;
    for (let x = 0; x < w; x += 1) {
      const ch = flipX ? line[w - 1 - x] : line[x];
      const fill = colorForToken(ch, palette);
      if (!fill) {
        continue;
      }
      ctx.fillStyle = fill;
      ctx.fillRect(ox + x, oy + y, 1, 1);
    }
  }
}

export function drawSeraphSprite(
  ctx: PixelRenderSurface,
  pxX: number,
  pxY: number,
  facing: VillageFacing,
  moving: boolean,
  walkPhase: number,
  palette: VillagePalette,
): void {
  const stepA = Math.floor(walkPhase / 4) % 2 === 0;
  const bob = moving ? (stepA ? -1 : 0) : Math.floor(walkPhase / 8) % 2 === 0 ? 0 : -1;

  // Soft pixel ground shadow.
  ctx.globalAlpha = 0.28;
  ctx.fillStyle = palette.outline;
  ctx.fillRect(Math.floor(pxX) + 3, Math.floor(pxY) + 12, 10, 3);
  ctx.fillRect(Math.floor(pxX) + 4, Math.floor(pxY) + 11, 8, 1);
  ctx.globalAlpha = 1;

  let grid: ReadonlyArray<string>;
  let flipX = false;
  switch (facing) {
    case VillageFacing.Up:
      grid = moving && !stepA ? SERAPH_UP_STEP : SERAPH_UP_IDLE;
      break;
    case VillageFacing.Right:
      grid = moving && !stepA ? SERAPH_RIGHT_STEP : SERAPH_RIGHT_IDLE;
      break;
    case VillageFacing.Left:
      grid = moving && !stepA ? SERAPH_RIGHT_STEP : SERAPH_RIGHT_IDLE;
      flipX = true;
      break;
    case VillageFacing.Down:
    default:
      grid = moving ? (stepA ? SERAPH_DOWN_STEP_A : SERAPH_DOWN_STEP_B) : SERAPH_DOWN_IDLE;
      break;
  }

  // Anchor 16×16 sprite so feet sit nicely near the bottom of the 16×16 tile.
  drawAsciiSprite(ctx, grid, pxX, pxY - 2 + bob, palette, flipX);
}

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
  const floatY = tick % 8 < 4 ? -1 : 0;
  let grid: ReadonlyArray<string>;
  switch (emote) {
    case VillageEmote.Listen:
      grid = EMOTE_LISTEN;
      break;
    case VillageEmote.Think:
      grid = EMOTE_THINK;
      break;
    case VillageEmote.Speak:
      grid = EMOTE_SPEAK;
      break;
    case VillageEmote.Alert:
      grid = EMOTE_ALERT;
      break;
  }
  drawAsciiSprite(ctx, grid, pxX + 4, pxY - 12 + floatY, palette);
}

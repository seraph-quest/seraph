import { CompanionState } from "../types";
import { getLandmarkById, isTileWalkable, samePoint, VILLAGE_LANDMARKS } from "./map";
import {
  VILLAGE_COLS,
  VILLAGE_TILE_SIZE,
  VillageFacing,
  VillageLandmarkId,
  type VillageAgentState,
  type VillagePoint,
} from "./types";

const DIRS: ReadonlyArray<VillagePoint> = [
  { col: 0, row: -1 },
  { col: 1, row: 0 },
  { col: 0, row: 1 },
  { col: -1, row: 0 },
];

const PIXELS_PER_STEP = 2; // 8 ticks per 16px tile at 125ms = brisk, charming 1s/tile GBA walk.
const MIN_DWELL_TICKS = 24;
const DWELL_SPAN_TICKS = 21; // 24..44 inclusive.

/** Deterministic 32-bit LCG (zero Math.random). */
export function nextPrng(seed: number): number {
  return (Math.imul(seed, 1664525) + 1013904223) >>> 0;
}

function pointKey(p: VillagePoint): number {
  return p.row * VILLAGE_COLS + p.col;
}

/** 4-directional BFS returning path steps excluding `start` and including `goal`. */
export function findTilePath(start: VillagePoint, goal: VillagePoint): VillagePoint[] {
  if (!isTileWalkable(start.col, start.row) || !isTileWalkable(goal.col, goal.row)) {
    return [];
  }
  if (samePoint(start, goal)) {
    return [];
  }

  const queue: VillagePoint[] = [start];
  const cameFrom = new Map<number, VillagePoint | null>();
  cameFrom.set(pointKey(start), null);

  let head = 0;
  while (head < queue.length) {
    const current = queue[head];
    head += 1;
    if (samePoint(current, goal)) {
      const path: VillagePoint[] = [];
      let cursor: VillagePoint | null = current;
      while (cursor && !samePoint(cursor, start)) {
        path.push(cursor);
        cursor = cameFrom.get(pointKey(cursor)) ?? null;
      }
      path.reverse();
      return path;
    }

    for (const d of DIRS) {
      const next: VillagePoint = { col: current.col + d.col, row: current.row + d.row };
      if (!isTileWalkable(next.col, next.row)) {
        continue;
      }
      const key = pointKey(next);
      if (cameFrom.has(key)) {
        continue;
      }
      cameFrom.set(key, current);
      queue.push(next);
    }
  }

  return [];
}

export function preferredLandmarkForState(
  state: CompanionState,
  pendingApprovals: number,
): VillageLandmarkId | null {
  if (state === CompanionState.Alert || pendingApprovals > 0) {
    return VillageLandmarkId.GuildBoard;
  }
  if (state === CompanionState.Thinking) {
    return VillageLandmarkId.ArcaneLibrary;
  }
  if (state === CompanionState.Listening || state === CompanionState.Speaking) {
    return VillageLandmarkId.SanctumFountain;
  }
  return null;
}

export function facingBetween(from: VillagePoint, to: VillagePoint): VillageFacing {
  const dc = to.col - from.col;
  const dr = to.row - from.row;
  if (Math.abs(dc) > Math.abs(dr)) {
    return dc < 0 ? VillageFacing.Left : VillageFacing.Right;
  }
  if (dr !== 0) {
    return dr < 0 ? VillageFacing.Up : VillageFacing.Down;
  }
  return VillageFacing.Down;
}

export function createInitialAgentState(seed = 0x5e2a9103): VillageAgentState {
  const start = getLandmarkById(VillageLandmarkId.SanctumFountain).approach;
  return {
    tile: { col: start.col, row: start.row },
    pxX: start.col * VILLAGE_TILE_SIZE,
    pxY: start.row * VILLAGE_TILE_SIZE,
    facing: VillageFacing.Down,
    path: [],
    targetLandmark: VillageLandmarkId.SanctumFountain,
    dwellTicks: MIN_DWELL_TICKS,
    walkPhase: 0,
    moving: false,
    seed: seed >>> 0,
  };
}

function chooseNextIdleLandmark(
  current: VillageLandmarkId,
  seed: number,
): { id: VillageLandmarkId; nextSeed: number } {
  const candidates = VILLAGE_LANDMARKS.filter((lm) => lm.id !== current);
  const s1 = nextPrng(seed);
  const chosen = candidates[s1 % candidates.length];
  return { id: chosen.id, nextSeed: s1 };
}

export function stepVillageAgent(
  agent: VillageAgentState,
  state: CompanionState,
  pendingApprovals = 0,
): VillageAgentState {
  let tile = agent.tile;
  let pxX = agent.pxX;
  let pxY = agent.pxY;
  let facing = agent.facing;
  let path = agent.path;
  let targetLandmark = agent.targetLandmark;
  let dwellTicks = agent.dwellTicks;
  let walkPhase = agent.walkPhase;
  let seed = agent.seed;

  const preferred = preferredLandmarkForState(state, pendingApprovals);
  if (preferred !== null && preferred !== targetLandmark) {
    targetLandmark = preferred;
    const goal = getLandmarkById(preferred).approach;
    path = findTilePath(tile, goal);
    if (
      path.length === 0
      && (pxX !== goal.col * VILLAGE_TILE_SIZE || pxY !== goal.row * VILLAGE_TILE_SIZE)
    ) {
      path = [goal];
    }
    dwellTicks = MIN_DWELL_TICKS;
  }

  // Advance pixel movement toward next path tile.
  if (path.length > 0) {
    const nextTile = path[0];
    const destX = nextTile.col * VILLAGE_TILE_SIZE;
    const destY = nextTile.row * VILLAGE_TILE_SIZE;
    const dx = destX - pxX;
    const dy = destY - pxY;

    if (dx !== 0 || dy !== 0) {
      facing = dx < 0 ? VillageFacing.Left : dx > 0 ? VillageFacing.Right : dy < 0 ? VillageFacing.Up : VillageFacing.Down;
      if (dx !== 0) {
        pxX += Math.sign(dx) * Math.min(PIXELS_PER_STEP, Math.abs(dx));
      } else if (dy !== 0) {
        pxY += Math.sign(dy) * Math.min(PIXELS_PER_STEP, Math.abs(dy));
      }
      walkPhase = (walkPhase + 1) % 16;
      if (pxX === destX && pxY === destY) {
        tile = nextTile;
        path = path.slice(1);
      }
      return {
        tile,
        pxX,
        pxY,
        facing,
        path,
        targetLandmark,
        dwellTicks,
        walkPhase,
        moving: true,
        seed,
      };
    }

    tile = nextTile;
    path = path.slice(1);
  }

  // Arrived at goal.
  if (preferred !== null) {
    const goal = getLandmarkById(preferred).approach;
    if (
      samePoint(tile, goal)
      && pxX === goal.col * VILLAGE_TILE_SIZE
      && pxY === goal.row * VILLAGE_TILE_SIZE
    ) {
      facing =
        preferred === VillageLandmarkId.SanctumFountain
          ? VillageFacing.Down
          : preferred === VillageLandmarkId.ArcaneLibrary || preferred === VillageLandmarkId.GuildBoard
            ? VillageFacing.Up
            : VillageFacing.Down;
      return {
        tile,
        pxX,
        pxY,
        facing,
        path: [],
        targetLandmark,
        dwellTicks,
        walkPhase: (walkPhase + 1) % 16,
        moving: false,
        seed,
      };
    }
    path = findTilePath(tile, goal);
  } else if (dwellTicks > 0) {
    dwellTicks -= 1;
    walkPhase = (walkPhase + 1) % 16;
    facing =
      targetLandmark === VillageLandmarkId.ArcaneLibrary ||
      targetLandmark === VillageLandmarkId.GuildBoard ||
      targetLandmark === VillageLandmarkId.ForgeArmory
        ? VillageFacing.Up
        : VillageFacing.Down;
  } else {
    const nextChoice = chooseNextIdleLandmark(targetLandmark, seed);
    seed = nextPrng(nextChoice.nextSeed);
    targetLandmark = nextChoice.id;
    const goal = getLandmarkById(targetLandmark).approach;
    path = findTilePath(tile, goal);
    dwellTicks = MIN_DWELL_TICKS + (seed % DWELL_SPAN_TICKS);
  }

  return {
    tile,
    pxX,
    pxY,
    facing,
    path,
    targetLandmark,
    dwellTicks,
    walkPhase,
    moving: false,
    seed,
  };
}

import seraphAngelLightPng from "./pixel/seraph-angel-light.png";
import seraphAngelDarkPng from "./pixel/seraph-angel-dark.png";

export const SERAPH_ANGEL_LIGHT = seraphAngelLightPng;
export const SERAPH_ANGEL_DARK = seraphAngelDarkPng;

export const SERAPH_ANGEL_ASSETS = {
  light: seraphAngelLightPng,
  dark: seraphAngelDarkPng,
} as const;

export const PIXEL_SPRITES = {
  idle: seraphAngelLightPng,
  listening: seraphAngelLightPng,
  thinking: seraphAngelLightPng,
  speaking: seraphAngelLightPng,
  alert: seraphAngelLightPng,
  active: seraphAngelLightPng,
} as const;

export const PIXEL_SPRITE_FRAMES = {
  idle: [seraphAngelLightPng],
  listening: [seraphAngelLightPng],
  thinking: [seraphAngelLightPng],
  speaking: [seraphAngelLightPng],
  alert: [seraphAngelLightPng],
} as const;

export const PIXEL_WALK_FRAMES = {
  right: [seraphAngelLightPng],
  left: [seraphAngelLightPng],
} as const;

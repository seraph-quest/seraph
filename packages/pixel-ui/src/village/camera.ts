export const VILLAGE_CAMERA_STORAGE_KEY = "seraph.village_camera_v1";

export interface VillageCameraState {
  cx: number;
  cy: number;
  zoom: number;
  follow: boolean;
}

export interface CameraRect {
  left: number;
  top: number;
  width: number;
  height: number;
}

export interface CameraTransform {
  tx: number;
  ty: number;
  scale: number;
}

/**
 * Guarantees full-bleed cover with zero letterbox strips on any viewport ratio.
 */
export function computeMinZoom(
  viewportW: number,
  viewportH: number,
  worldW: number,
  worldH: number,
): number {
  if (
    !Number.isFinite(viewportW)
    || !Number.isFinite(viewportH)
    || !Number.isFinite(worldW)
    || !Number.isFinite(worldH)
    || viewportW <= 0
    || viewportH <= 0
    || worldW <= 0
    || worldH <= 0
  ) {
    return 1;
  }
  return Math.max(viewportW / worldW, viewportH / worldH);
}

export function computeMaxZoom(minZoom: number): number {
  const safe = Number.isFinite(minZoom) && minZoom > 0 ? minZoom : 1;
  return Math.max(safe * 3.5, 4.0);
}

export function clampCamera(
  state: VillageCameraState,
  viewportW: number,
  viewportH: number,
  worldW: number,
  worldH: number,
): VillageCameraState {
  const safeVW = Number.isFinite(viewportW) && viewportW > 0 ? viewportW : worldW;
  const safeVH = Number.isFinite(viewportH) && viewportH > 0 ? viewportH : worldH;
  const zMin = computeMinZoom(safeVW, safeVH, worldW, worldH);
  const zMax = computeMaxZoom(zMin);
  const rawZoom = Number.isFinite(state.zoom) && state.zoom > 0 ? state.zoom : zMin;
  const zoom = Math.min(zMax, Math.max(zMin, rawZoom));

  const halfViewW = safeVW / (2 * zoom);
  const halfViewH = safeVH / (2 * zoom);

  const minCx = Math.min(worldW / 2, halfViewW);
  const maxCx = Math.max(worldW / 2, worldW - halfViewW);
  const minCy = Math.min(worldH / 2, halfViewH);
  const maxCy = Math.max(worldH / 2, worldH - halfViewH);

  const rawCx = Number.isFinite(state.cx) ? state.cx : worldW / 2;
  const rawCy = Number.isFinite(state.cy) ? state.cy : worldH / 2;

  return {
    cx: Math.min(maxCx, Math.max(minCx, rawCx)),
    cy: Math.min(maxCy, Math.max(minCy, rawCy)),
    zoom,
    follow: Boolean(state.follow),
  };
}

export function defaultCameraForViewport(
  viewportW: number,
  viewportH: number,
  focusX: number,
  focusY: number,
  worldW: number,
  worldH: number,
): VillageCameraState {
  const zMin = computeMinZoom(viewportW, viewportH, worldW, worldH);
  const zMax = computeMaxZoom(zMin);
  const zoom = Math.min(zMax, Math.max(zMin, zMin * 1.45));
  return clampCamera(
    { cx: focusX, cy: focusY, zoom, follow: true },
    viewportW,
    viewportH,
    worldW,
    worldH,
  );
}

export function fitWorldCamera(
  viewportW: number,
  viewportH: number,
  worldW: number,
  worldH: number,
): VillageCameraState {
  const zMin = computeMinZoom(viewportW, viewportH, worldW, worldH);
  return clampCamera(
    { cx: worldW / 2, cy: worldH / 2, zoom: zMin, follow: false },
    viewportW,
    viewportH,
    worldW,
    worldH,
  );
}

export function computeCameraTransform(
  state: VillageCameraState,
  viewportW: number,
  viewportH: number,
): CameraTransform {
  const scale = state.zoom;
  const tx = viewportW / 2 - state.cx * scale;
  const ty = viewportH / 2 - state.cy * scale;
  return { tx, ty, scale };
}

export function screenToWorld(
  clientX: number,
  clientY: number,
  rect: CameraRect,
  state: VillageCameraState,
): { x: number; y: number } {
  const localX = clientX - rect.left;
  const localY = clientY - rect.top;
  const { tx, ty, scale } = computeCameraTransform(state, rect.width, rect.height);
  if (!Number.isFinite(scale) || scale <= 0) {
    return { x: state.cx, y: state.cy };
  }
  return {
    x: (localX - tx) / scale,
    y: (localY - ty) / scale,
  };
}

/**
 * Zooms keeping the world pixel under `(clientX, clientY)` stationary.
 */
export function zoomAboutPoint(
  state: VillageCameraState,
  nextZoomRaw: number,
  clientX: number,
  clientY: number,
  rect: CameraRect,
  worldW: number,
  worldH: number,
): VillageCameraState {
  const zMin = computeMinZoom(rect.width, rect.height, worldW, worldH);
  const zMax = computeMaxZoom(zMin);
  const nextZoom = Math.min(zMax, Math.max(zMin, Number.isFinite(nextZoomRaw) ? nextZoomRaw : state.zoom));

  const anchor = screenToWorld(clientX, clientY, rect, state);
  const localX = clientX - rect.left;
  const localY = clientY - rect.top;
  const nextCx = anchor.x + (rect.width / 2 - localX) / nextZoom;
  const nextCy = anchor.y + (rect.height / 2 - localY) / nextZoom;

  return clampCamera(
    { cx: nextCx, cy: nextCy, zoom: nextZoom, follow: state.follow },
    rect.width,
    rect.height,
    worldW,
    worldH,
  );
}

export function loadStoredCamera(
  viewportW: number,
  viewportH: number,
  focusX: number,
  focusY: number,
  worldW: number,
  worldH: number,
): VillageCameraState {
  const fallback = defaultCameraForViewport(viewportW, viewportH, focusX, focusY, worldW, worldH);
  if (typeof window === "undefined") {
    return fallback;
  }
  try {
    const raw = window.localStorage.getItem(VILLAGE_CAMERA_STORAGE_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw) as Partial<VillageCameraState>;
    if (
      typeof parsed?.cx !== "number"
      || typeof parsed?.cy !== "number"
      || typeof parsed?.zoom !== "number"
      || !Number.isFinite(parsed.cx)
      || !Number.isFinite(parsed.cy)
      || !Number.isFinite(parsed.zoom)
      || parsed.zoom <= 0
    ) {
      return fallback;
    }
    return clampCamera(
      {
        cx: parsed.cx,
        cy: parsed.cy,
        zoom: parsed.zoom,
        follow: typeof parsed.follow === "boolean" ? parsed.follow : true,
      },
      viewportW,
      viewportH,
      worldW,
      worldH,
    );
  } catch {
    return fallback;
  }
}

export function saveStoredCamera(state: VillageCameraState): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.localStorage.setItem(
      VILLAGE_CAMERA_STORAGE_KEY,
      JSON.stringify({
        cx: Math.round(state.cx * 10) / 10,
        cy: Math.round(state.cy * 10) / 10,
        zoom: Math.round(state.zoom * 1000) / 1000,
        follow: state.follow,
      }),
    );
  } catch {
    // Ignore storage write restrictions.
  }
}

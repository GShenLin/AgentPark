export const MIN_IMAGE_SCALE = 1
export const MAX_IMAGE_SCALE = 8
export const IMAGE_ZOOM_STOPS = [1, 1.25, 1.5, 2, 2.5, 3, 4, 6, 8] as const

const SNAP_TO_MIN_EPSILON = 0.015
const OVERFLOW_EPSILON = 0.5
const STEP_EPSILON = 0.02

export interface ImageViewportMetrics {
  stageWidth: number
  stageHeight: number
  baseWidth: number
  baseHeight: number
}

export interface ImageTransform {
  scale: number
  x: number
  y: number
}

export function clampImageScale(scale: number): number {
  if (!Number.isFinite(scale) || scale <= MIN_IMAGE_SCALE + SNAP_TO_MIN_EPSILON) {
    return MIN_IMAGE_SCALE
  }
  return Math.min(MAX_IMAGE_SCALE, scale)
}

export function getPanBounds(
  scale: number,
  metrics: ImageViewportMetrics,
): { maxX: number; maxY: number } {
  const safeScale = clampImageScale(scale)
  if (
    metrics.stageWidth <= 0 ||
    metrics.stageHeight <= 0 ||
    metrics.baseWidth <= 0 ||
    metrics.baseHeight <= 0
  ) {
    return { maxX: 0, maxY: 0 }
  }
  const maxX = Math.max(0, (metrics.baseWidth * safeScale - metrics.stageWidth) / 2)
  const maxY = Math.max(0, (metrics.baseHeight * safeScale - metrics.stageHeight) / 2)
  return { maxX, maxY }
}

export function hasPanOverflow(scale: number, metrics: ImageViewportMetrics): boolean {
  const { maxX, maxY } = getPanBounds(scale, metrics)
  return maxX > OVERFLOW_EPSILON || maxY > OVERFLOW_EPSILON
}

export function clampImagePan(
  x: number,
  y: number,
  scale: number,
  metrics: ImageViewportMetrics,
): { x: number; y: number } {
  const safeScale = clampImageScale(scale)
  if (safeScale <= MIN_IMAGE_SCALE) return { x: 0, y: 0 }
  const { maxX, maxY } = getPanBounds(safeScale, metrics)
  const clampedX = maxX > OVERFLOW_EPSILON ? Math.max(-maxX, Math.min(maxX, x)) : 0
  const clampedY = maxY > OVERFLOW_EPSILON ? Math.max(-maxY, Math.min(maxY, y)) : 0
  return {
    x: Object.is(clampedX, -0) ? 0 : clampedX,
    y: Object.is(clampedY, -0) ? 0 : clampedY,
  }
}

export function zoomImageAtPoint(
  current: ImageTransform,
  nextScale: number,
  cursorOffset: { x: number; y: number },
  metrics: ImageViewportMetrics,
): ImageTransform {
  const oldScale = clampImageScale(current.scale)
  const clampedScale = clampImageScale(nextScale)
  if (clampedScale <= MIN_IMAGE_SCALE) {
    return { scale: MIN_IMAGE_SCALE, x: 0, y: 0 }
  }
  const ratio = clampedScale / oldScale
  const targetX = cursorOffset.x - (cursorOffset.x - current.x) * ratio
  const targetY = cursorOffset.y - (cursorOffset.y - current.y) * ratio
  const clamped = clampImagePan(targetX, targetY, clampedScale, metrics)
  return { scale: clampedScale, x: clamped.x, y: clamped.y }
}

export function wheelScaleFactor(deltaY: number, deltaMode: number): number {
  if (!Number.isFinite(deltaY) || deltaY === 0) return 1
  const pixelDelta = deltaMode === 1 ? deltaY * 32 : deltaMode === 2 ? deltaY * 300 : deltaY
  const factor = Math.exp(-pixelDelta * 0.0022)
  return Math.max(0.7, Math.min(1.45, factor))
}

export function stepImageScale(currentScale: number, direction: 1 | -1): number {
  const safeScale = clampImageScale(currentScale)
  if (direction > 0) {
    const next = IMAGE_ZOOM_STOPS.find(stop => stop > safeScale + STEP_EPSILON)
    return next ?? MAX_IMAGE_SCALE
  }
  for (let index = IMAGE_ZOOM_STOPS.length - 1; index >= 0; index -= 1) {
    const stop = IMAGE_ZOOM_STOPS[index]!
    if (stop < safeScale - STEP_EPSILON) return stop
  }
  return MIN_IMAGE_SCALE
}

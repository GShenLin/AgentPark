import { describe, expect, it } from 'vitest'
import {
  MAX_IMAGE_SCALE,
  MIN_IMAGE_SCALE,
  clampImagePan,
  clampImageScale,
  getPanBounds,
  hasPanOverflow,
  stepImageScale,
  wheelScaleFactor,
  zoomImageAtPoint,
} from '../src/components/imagePreviewViewport'

describe('imagePreviewViewport', () => {
  const wideMetrics = { stageWidth: 1000, stageHeight: 600, baseWidth: 1000, baseHeight: 500 }

  it('clamps scale within valid bounds and snaps near-1x back to 1x', () => {
    expect(clampImageScale(0.4)).toBe(MIN_IMAGE_SCALE)
    expect(clampImageScale(1.01)).toBe(MIN_IMAGE_SCALE)
    expect(clampImageScale(2.5)).toBe(2.5)
    expect(clampImageScale(12)).toBe(MAX_IMAGE_SCALE)
    expect(clampImageScale(Number.NaN)).toBe(MIN_IMAGE_SCALE)
  })

  it('computes overflow bounds only for axes exceeding the stage', () => {
    expect(getPanBounds(1, wideMetrics)).toEqual({ maxX: 0, maxY: 0 })
    expect(hasPanOverflow(1, wideMetrics)).toBe(false)

    // At 1.1x: width=1100 (>1000 => maxX=50), height=550 (<=600 => maxY=0)
    expect(getPanBounds(1.1, wideMetrics)).toEqual({ maxX: 50, maxY: 0 })
    expect(hasPanOverflow(1.1, wideMetrics)).toBe(true)

    // At 2x: width=2000 (maxX=500), height=1000 (maxY=200)
    expect(getPanBounds(2, wideMetrics)).toEqual({ maxX: 500, maxY: 200 })
  })

  it('clamps pan offsets to the image edges and resets to origin at 1x', () => {
    expect(clampImagePan(120, -80, 1, wideMetrics)).toEqual({ x: 0, y: 0 })
    expect(clampImagePan(800, -400, 2, wideMetrics)).toEqual({ x: 500, y: -200 })
    expect(clampImagePan(30, 80, 1.1, wideMetrics)).toEqual({ x: 30, y: 0 })
  })

  it('anchors cursor position when zooming in and resets pan when zooming back to 1x', () => {
    const zoomed = zoomImageAtPoint(
      { scale: 1, x: 0, y: 0 },
      2,
      { x: 150, y: -80 },
      wideMetrics,
    )
    expect(zoomed).toEqual({ scale: 2, x: -150, y: 80 })

    const reset = zoomImageAtPoint(zoomed, 1, { x: 150, y: -80 }, wideMetrics)
    expect(reset).toEqual({ scale: 1, x: 0, y: 0 })
  })

  it('scales wheel delta smoothly across delta modes and clamps spikes', () => {
    expect(wheelScaleFactor(0, 0)).toBe(1)
    expect(wheelScaleFactor(-100, 0)).toBeGreaterThan(1.15)
    expect(wheelScaleFactor(100, 0)).toBeLessThan(0.85)
    expect(wheelScaleFactor(-3, 1)).toBeGreaterThan(1.15)
    expect(wheelScaleFactor(-5000, 0)).toBe(1.45)
    expect(wheelScaleFactor(5000, 0)).toBe(0.7)
  })

  it('steps cleanly across discrete zoom stops', () => {
    expect(stepImageScale(1, 1)).toBe(1.25)
    expect(stepImageScale(1.24, 1)).toBe(1.5)
    expect(stepImageScale(2, -1)).toBe(1.5)
    expect(stepImageScale(1, -1)).toBe(1)
    expect(stepImageScale(8, 1)).toBe(8)
  })
})

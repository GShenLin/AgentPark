import { describe, expect, it } from 'vitest'
import { enclosingBoardRect, fitBoardScale, getBoardSurface } from '../src/components/agent-board/boardLayout'

const viewport = { width: 1000, height: 700 }

describe('board viewport layout', () => {
  it('bounds nodes and groups including frames above or to the left of the origin', () => {
    const bounds = enclosingBoardRect([
      { x: 600, y: 320, width: 230, height: 250 },
      { x: -30, y: -10, width: 300, height: 250 },
    ])
    expect(bounds).toEqual({ x: -30, y: -10, width: 860, height: 580 })
    expect(getBoardSurface(bounds, viewport, 0.5)).toEqual({
      origin: { x: 300, y: 210 }, overflowWidth: null, overflowHeight: null,
    })
  })

  it('keeps the empty board exactly the size of the viewport', () => {
    expect(enclosingBoardRect([])).toBeNull()
    expect(getBoardSurface(null, viewport, 1)).toEqual({
      origin: { x: 500, y: 350 }, overflowWidth: null, overflowHeight: null,
    })
  })

  it('adds scroll space only along axes where scaled content exceeds the viewport', () => {
    expect(getBoardSurface({ x: 1000, y: 800, width: 2000, height: 400 }, viewport, 0.8)).toEqual({
      origin: { x: -760, y: -450 }, overflowWidth: 1680, overflowHeight: null,
    })
  })

  it('scales to the available width and height and caps the overview at 100%', () => {
    expect(fitBoardScale({ width: 230, height: 250 }, viewport)).toBe(1)
    expect(fitBoardScale({ width: 1840, height: 620 }, viewport)).toBe(0.5)
    expect(fitBoardScale({ width: 2000, height: 3100 }, viewport)).toBe(0.2)
  })

  it('does not create a scrollbar from fractional math at an exact fit', () => {
    const frame = { width: 650, height: 700 }
    const bounds = { x: 1200, y: 0, width: 823, height: 140 }
    expect(getBoardSurface(bounds, frame, fitBoardScale(bounds, frame))).toMatchObject({
      overflowWidth: null, overflowHeight: null,
    })
  })

  it('uses the same padding for fitting and rendering a short viewport', () => {
    const frame = { width: 650, height: 100 }
    const bounds = { x: 0, y: 0, width: 823, height: 40 }
    expect(getBoardSurface(bounds, frame, fitBoardScale(bounds, frame))).toMatchObject({
      overflowWidth: null, overflowHeight: null,
    })
  })
})

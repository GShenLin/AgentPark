import { describe, expect, it } from 'vitest'
import {
  boardPointToGridPosition,
  findAvailableGridOrigin,
  gridRectangleCellKeys,
  normalizeBoardGridSettings,
  normalizeBoardLayoutDefaults,
  occupiedGridCellKeys,
  sanitizeNodeGridUi,
  serializeBoardGridSettings,
} from '../src/components/agent-board/boardGrid'

const grid = { cellWidth: 300, cellHeight: 320 }

describe('board grid', () => {
  it('preserves workspace dimensions outside the old bounds', () => {
    expect(normalizeBoardLayoutDefaults({
      boardLayout: {
        gridCellWidth: 80,
        gridCellHeight: 2400,
        nodeWidth: 24,
        nodeHeight: 2500,
      },
    })).toEqual({ cellWidth: 80, cellHeight: 2400, nodeWidth: 24, nodeHeight: 2500 })
  })

  it('round-trips grid sizes without clamping', () => {
    const layout = { grid: { cell_width: 3000, cell_height: 120 } }
    expect(serializeBoardGridSettings(normalizeBoardGridSettings(layout))).toEqual(layout)
  })

  it('preserves node sizes outside the old bounds', () => {
    const ui = { grid_x: 1, grid_y: 2, width: 2400, height: 16 }
    expect(sanitizeNodeGridUi(ui)).toEqual(ui)
  })

  it.each([0, -1, 2.5, true, '120', null, Infinity, Number.MAX_SAFE_INTEGER + 1])('rejects an invalid dimension: %s', (gridCellHeight) => {
    expect(() => normalizeBoardLayoutDefaults({ boardLayout: { gridCellHeight } })).toThrow('boardLayout.gridCellHeight')
  })

  it('snaps a canvas point to the nearest grid origin', () => {
    expect(boardPointToGridPosition({ x: 449, y: 481 }, grid)).toEqual({ grid_x: 1, grid_y: 2 })
    expect(boardPointToGridPosition({ x: 451, y: 479 }, grid)).toEqual({ grid_x: 2, grid_y: 1 })
  })

  it('marks every cell covered by a large node', () => {
    const occupied = occupiedGridCellKeys(
      [{ id: 'wide', ui: { grid_x: 2, grid_y: 3, width: 601, height: 641 } }],
      grid,
    )
    expect(occupied).toEqual(gridRectangleCellKeys({ grid_x: 2, grid_y: 3 }, 3, 3))
  })

  it('finds a nearest origin whose whole rectangle is free', () => {
    const occupied = gridRectangleCellKeys({ grid_x: 1, grid_y: 1 }, 2, 2)
    const result = findAvailableGridOrigin(occupied, { width: 601, height: 321 }, grid, { grid_x: 1, grid_y: 1 })
    const resultCells = gridRectangleCellKeys(result, 3, 2)
    expect(Array.from(resultCells).some((key) => occupied.has(key))).toBe(false)
  })
})

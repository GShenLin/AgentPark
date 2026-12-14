import { describe, expect, it } from 'vitest'
import { nodeCardHeight, nodeCardWidth } from '../src/components/agent-board/boardModel'
import type { NodeCard } from '../src/components/agent-board/context'
import { edgeResizeSize } from '../src/components/agent-board/edgeResize'

describe('node resize', () => {
  it('can shrink a node below the default card dimensions', () => {
    expect(edgeResizeSize(
      { handle: 'bottom-right', startWidth: 230, startHeight: 250 },
      { dx: -206.3, dy: -234.3 },
    )).toEqual({ width: 24, height: 16 })
  })

  it('resizes and renders nodes above the old maximum sizes', () => {
    const size = edgeResizeSize(
      { handle: 'bottom-right', startWidth: 230, startHeight: 250 },
      { dx: 2200, dy: 2300 },
    )
    expect(size).toEqual({ width: 2430, height: 2550 })
    const node = { ui: { grid_x: 0, grid_y: 0, ...size } } as NodeCard
    expect(nodeCardWidth(node)).toBe(2430)
    expect(nodeCardHeight(node)).toBe(2550)
  })
})

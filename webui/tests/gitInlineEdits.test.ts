import { describe, expect, it } from 'vitest'
import {
  applyLineEdits,
  pruneUnchangedLineEdits,
  stepFileListIndex,
} from '../src/components/git/inlineDiffEdits'

describe('inlineDiffEdits', () => {
  it('applies single and multi-line edits anchored to original line numbers and preserves trailing newline', () => {
    const original = 'line1\nline2\nline3\n'
    const updated = applyLineEdits(original, {
      2: 'line2a\nline2b',
      3: 'line3-updated',
    })
    expect(updated).toBe('line1\nline2a\nline2b\nline3-updated\n')

    const noTrailing = applyLineEdits('a\nb', { 2: 'b2' })
    expect(noTrailing).toBe('a\nb2')
  })

  it('prunes edits that revert back to original line text', () => {
    const original = 'alpha\nbeta\ngamma\n'
    const pruned = pruneUnchangedLineEdits(original, {
      1: 'alpha',
      2: 'beta-edited',
    })
    expect(pruned).toEqual({ 2: 'beta-edited' })
  })

  it('steps changed-file selection index safely with ArrowUp and ArrowDown', () => {
    expect(stepFileListIndex(-1, 3, 1)).toBe(0)
    expect(stepFileListIndex(-1, 3, -1)).toBe(2)
    expect(stepFileListIndex(0, 3, 1)).toBe(1)
    expect(stepFileListIndex(2, 3, 1)).toBe(2)
    expect(stepFileListIndex(1, 3, -1)).toBe(0)
    expect(stepFileListIndex(0, 3, -1)).toBe(0)
    expect(stepFileListIndex(0, 0, 1)).toBe(-1)
  })
})

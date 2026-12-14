import { describe, expect, it, vi } from 'vitest'
import { effectScope } from 'vue'
import { useTouchLongPress } from '../src/composables/useTouchLongPress'
import { parseFilePatches } from '../src/utils/responseMetadataDiff'

describe('useTouchLongPress', () => {
  it('fires after delay, suppresses click, and cancels on movement', () => {
    vi.useFakeTimers()
    try {
      const fired: string[] = []
      const scope = effectScope()
      let api!: ReturnType<typeof useTouchLongPress<string>>
      scope.run(() => {
        api = useTouchLongPress<string>({
          delayMs: 400,
          moveThresholdPx: 10,
          onLongPress: (item) => fired.push(item),
        })
      })

      const touchEvent = (x: number, y: number) =>
        ({ touches: [{ clientX: x, clientY: y }] }) as unknown as TouchEvent

      api.onTouchStart(touchEvent(100, 100), 'agent-a')
      vi.advanceTimersByTime(399)
      expect(fired).toEqual([])
      vi.advanceTimersByTime(1)
      expect(fired).toEqual(['agent-a'])
      expect(api.consumeSuppressedClick()).toBe(true)
      expect(api.consumeSuppressedClick()).toBe(false)

      // Movement beyond threshold cancels long press
      api.onTouchStart(touchEvent(100, 100), 'agent-b')
      api.onTouchMove(touchEvent(120, 100))
      vi.advanceTimersByTime(500)
      expect(fired).toEqual(['agent-a'])

      scope.stop()
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('parseFilePatches with Git unified diff', () => {
  it('parses synthesized untracked create_file diff cleanly', () => {
    const patch = [
      'diff --git a/notes.md b/notes.md',
      'new file mode 100644',
      '--- /dev/null',
      '+++ b/notes.md',
      '@@ -0,0 +1,2 @@',
      '+# Title',
      '+Body',
    ].join('\n')
    const parsed = parseFilePatches(patch, 'notes.md')
    expect(parsed).toHaveLength(1)
    expect(parsed[0]?.operation).toBe('create_file')
    expect(parsed[0]?.path).toBe('notes.md')
    expect(parsed[0]?.hunks[0]?.rows).toHaveLength(2)
    expect(parsed[0]?.hunks[0]?.rows[0]?.after?.text).toBe('# Title')
    expect(parsed[0]?.hunks[0]?.rows[0]?.after?.lineNumber).toBe(1)
  })

  it('parses standard git diff with index header without splitting patches', () => {
    const patch = [
      'diff --git a/src/app.py b/src/app.py',
      'index 1111111..2222222 100644',
      '--- a/src/app.py',
      '+++ b/src/app.py',
      '@@ -1,2 +1,2 @@',
      ' line1',
      '-old_line',
      '+new_line',
    ].join('\n')
    const parsed = parseFilePatches(patch, 'src/app.py')
    expect(parsed).toHaveLength(1)
    expect(parsed[0]?.operation).toBe('update_file')
    expect(parsed[0]?.path).toBe('src/app.py')
    expect(parsed[0]?.hunks).toHaveLength(1)
    expect(parsed[0]?.hunks[0]?.rows[1]?.before?.text).toBe('old_line')
    expect(parsed[0]?.hunks[0]?.rows[1]?.after?.text).toBe('new_line')
  })
})

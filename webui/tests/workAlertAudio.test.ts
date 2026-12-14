import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import 'vue'

vi.mock('../src/api', () => ({ getActiveApiBase: () => '' }))
let focused = true
let stop: (() => void) | undefined
const starts = vi.fn()
let storage: Map<string, string>

beforeEach(() => {
  vi.resetModules()
  starts.mockReset()
  focused = true
  storage = new Map()
  class Context {
    state = 'running'
    currentTime = 0
    destination = {}
    createGain = () => ({ gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} }, connect() {} })
    createOscillator = () => ({ type: '', frequency: { setValueAtTime() {} }, connect() {}, start: starts, stop() {} })
  }
  vi.stubGlobal('window', Object.assign(new EventTarget(), { AudioContext: Context, localStorage: {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => storage.set(key, value),
  } }))
  vi.stubGlobal('document', Object.assign(new EventTarget(), { visibilityState: 'visible', hasFocus: () => focused }))
  vi.stubGlobal('navigator', {})
})
afterEach(() => { stop?.(); stop = undefined; vi.unstubAllGlobals() })

describe('completion sound policy', () => {
  it.each([
    ['mute', true, false], ['mute', false, false],
    ['unfocused', true, false], ['unfocused', false, true],
    ['always', true, true], ['always', false, true], [undefined, true, true],
  ])('uses mode %s with window focus %s', async (mode, focus, plays) => {
    focused = Boolean(focus)
    const { playCompletionTone } = await import('../src/composables/workAlertAudio')
    await playCompletionTone('task', mode)
    expect(starts).toHaveBeenCalledTimes(plays ? 2 : 0)
  })

  it('coordinates duplicate completion deliveries from several windows', async () => {
    let previous = Promise.resolve()
    vi.stubGlobal('navigator', { locks: {
      request: (_name: string, callback: () => void) => {
        const next = previous.then(callback)
        previous = next
        return next
      },
    } })
    const { playCompletionTone } = await import('../src/composables/workAlertAudio')
    await Promise.all([playCompletionTone('same-task', 'always'), playCompletionTone('same-task', 'always')])
    expect(starts).toHaveBeenCalledTimes(2)
    await playCompletionTone('next-task', 'always')
    expect(starts).toHaveBeenCalledTimes(4)
  })

  it('keeps background mode quiet when another AgentPark window has focus', async () => {
    focused = false
    vi.stubGlobal('navigator', { locks: {
      query: async () => ({ held: [{ name: 'agentpark:completion-audio::focused' }] }),
      request: vi.fn(),
    } })
    const { playCompletionTone } = await import('../src/composables/workAlertAudio')
    await playCompletionTone('other-window', 'unfocused')
    expect(starts).not.toHaveBeenCalled()
  })

  it('reports focus while the window is in front and releases it on blur', async () => {
    const held = new Set<string>()
    vi.stubGlobal('navigator', { locks: {
      query: async () => ({ held: [...held].map(name => ({ name })) }),
      request: async (name: string, options: unknown, callback?: () => Promise<void>) => {
        if (typeof options === 'function') return options()
        held.add(name)
        try { await callback!() } finally { held.delete(name) }
      },
    } })
    const { initializeWorkAlertAudio, playCompletionTone } = await import('../src/composables/workAlertAudio')
    stop = initializeWorkAlertAudio()
    expect(held.has('agentpark:completion-audio::focused')).toBe(true)
    focused = false
    window.dispatchEvent(new Event('blur'))
    await playCompletionTone('after-blur', 'unfocused')
    expect(starts).toHaveBeenCalledTimes(2)
    expect(held.has('agentpark:completion-audio::focused')).toBe(false)
  })
})

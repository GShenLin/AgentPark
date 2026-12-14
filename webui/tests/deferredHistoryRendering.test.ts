import { afterEach, describe, expect, it, vi } from 'vitest'
import { createDeferredHistoryRendering } from '../src/composables/deferredHistoryRendering'

class Element {
  children: Element[] = []
  clientWidth = 800
  height = 400
  dataset: Record<string, string> = {}
  properties = new Map<string, string>()
  style = {
    getPropertyValue: (key: string) => this.properties.get(key) ?? '',
    setProperty: (key: string, value: string) => { this.properties.set(key, value) },
    removeProperty: (key: string) => this.properties.delete(key),
  }
  classList = { contains: (name: string) => name === 'turn-group' }
}

function setup() {
  let resize: ResizeObserverCallback
  const observe = vi.fn()
  const unobserve = vi.fn()
  const disconnect = vi.fn()
  vi.stubGlobal('HTMLElement', Element)
  vi.stubGlobal('CSS', { supports: () => true })
  const computedStyle = vi.fn((element: Element) => ({
    height: `${element.height}px`, boxSizing: 'border-box',
    paddingTop: '10px', paddingBottom: '10px', borderTopWidth: '1px', borderBottomWidth: '1px',
  }))
  vi.stubGlobal('getComputedStyle', computedStyle)
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: ResizeObserverCallback) { resize = callback }
    observe = observe
    unobserve = unobserve
    disconnect = disconnect
  })
  const root = new Element()
  const row = new Element()
  root.children = [row]
  const rendering = createDeferredHistoryRendering()
  return {
    root, row, rendering, disconnect, unobserve, computedStyle,
    prepare: () => rendering.prepare(root as unknown as HTMLElement),
    resize: (height: number) => resize!([
      { target: row, contentRect: { height } } as unknown as ResizeObserverEntry,
    ], {} as ResizeObserver),
  }
}

afterEach(() => vi.unstubAllGlobals())

describe('deferred history sizing', () => {
  it('retains the real content height before deferring and measures only new rows', () => {
    const { root, row, prepare, computedStyle } = setup()
    prepare()
    expect(row.style.getPropertyValue('--history-block-size')).toBe('378px')
    expect(row.dataset.historyMeasured).toBe('')
    prepare()
    expect(computedStyle).toHaveBeenCalledTimes(1)
    const appended = new Element()
    appended.height = 900
    root.children.push(appended)
    prepare()
    expect(appended.style.getPropertyValue('--history-block-size')).toBe('878px')
    expect(computedStyle).toHaveBeenCalledTimes(2)
  })

  it('remeasures wrapped text at the new width instead of using a stale observer height', () => {
    const { root, row, prepare, resize, computedStyle } = setup()
    prepare()
    root.clientWidth = 500
    row.height = 800
    const implementation = computedStyle.getMockImplementation()!
    computedStyle.mockImplementation(element => {
      expect(row.dataset.historyMeasured).toBeUndefined()
      return implementation(element)
    })
    resize(378)
    expect(row.style.getPropertyValue('--history-block-size')).toBe('778px')
    expect(row.dataset.historyMeasured).toBe('')
  })

  it('retains changes from expanded content and releases observers on removal and disposal', () => {
    const { root, row, rendering, prepare, resize, unobserve, disconnect } = setup()
    prepare()
    resize(678)
    expect(row.style.getPropertyValue('--history-block-size')).toBe('678px')
    const appended = new Element()
    root.children = [appended]
    prepare()
    expect(unobserve.mock.calls[0]?.[0]).toBe(row)
    rendering.dispose()
    expect(disconnect).toHaveBeenCalled()
    expect(appended.dataset.historyMeasured).toBeUndefined()
    expect(appended.style.getPropertyValue('--history-block-size')).toBe('')
  })

  it('leaves rendering alone when browser support is unavailable', () => {
    const { row, prepare, computedStyle } = setup()
    vi.stubGlobal('CSS', { supports: () => false })
    prepare()
    expect(computedStyle).not.toHaveBeenCalled()
    expect(row.dataset.historyMeasured).toBeUndefined()
  })
})

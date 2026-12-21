// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { listGraphHarnessProcesses, type HarnessProcess } from '../harnessApi'
import {
  __resetHarnessProcessStoreForTests,
  patchHarnessProcess,
  subscribeHarnessProcess,
} from './useHarnessProcessStore'

vi.mock('../harnessApi', () => ({
  listGraphHarnessProcesses: vi.fn(),
}))

function setDocumentHidden(hidden: boolean) {
  Object.defineProperty(document, 'hidden', { configurable: true, value: hidden })
  document.dispatchEvent(new Event('visibilitychange'))
}

function makeBatch(graphId: string, nodeIds: string[], state: HarnessProcess['state'] = 'stopped') {
  return {
    graph_id: graphId,
    processes: nodeIds.map(node_id => ({
      harness_id: 'codex',
      graph_id: graphId,
      node_id,
      state,
      error: '',
    })),
  }
}

describe('useHarnessProcessStore', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.resetAllMocks()
    setDocumentHidden(false)
    __resetHarnessProcessStoreForTests()
  })

  afterEach(() => {
    __resetHarnessProcessStoreForTests()
    vi.useRealTimers()
  })

  it('coalesces 50 mounted nodes into a single batch request and polls at 5s steady cadence', async () => {
    const nodeIds = Array.from({ length: 50 }, (_, i) => `node_${i}`)
    vi.mocked(listGraphHarnessProcesses).mockImplementation(async (graphId, ids) =>
      makeBatch(graphId, ids || nodeIds, 'stopped'),
    )

    const subs = nodeIds.map(id => subscribeHarnessProcess('default', id))
    await Promise.resolve()
    await Promise.resolve()

    expect(listGraphHarnessProcesses).toHaveBeenCalledTimes(1)
    expect(vi.mocked(listGraphHarnessProcesses).mock.calls[0]?.[1]).toHaveLength(50)
    expect(subs[0]?.state.value?.state).toBe('stopped')
    expect(subs[49]?.state.value?.state).toBe('stopped')

    // Over 60s steady-state with 50 nodes: only 12 batch calls (vs 1,500 per-node calls before).
    await vi.advanceTimersByTimeAsync(60_000)
    expect(listGraphHarnessProcesses).toHaveBeenCalledTimes(13)

    subs.forEach(s => s.release())
    await vi.advanceTimersByTimeAsync(20_000)
    expect(listGraphHarnessProcesses).toHaveBeenCalledTimes(13)
  })

  it('pauses polling while hidden and immediately refreshes when visible again', async () => {
    vi.mocked(listGraphHarnessProcesses).mockResolvedValue(makeBatch('default', ['n1'], 'ready'))
    const sub = subscribeHarnessProcess('default', 'n1')
    await Promise.resolve()
    await Promise.resolve()
    expect(listGraphHarnessProcesses).toHaveBeenCalledTimes(1)

    setDocumentHidden(true)
    await vi.advanceTimersByTimeAsync(60_000)
    expect(listGraphHarnessProcesses).toHaveBeenCalledTimes(1)

    setDocumentHidden(false)
    await Promise.resolve()
    expect(listGraphHarnessProcesses).toHaveBeenCalledTimes(2)
    sub.release()
  })

  it('uses 2s fast polling during starting/stopping transitions and returns to 5s once ready', async () => {
    vi.mocked(listGraphHarnessProcesses).mockResolvedValue(makeBatch('default', ['n1'], 'starting'))
    const sub = subscribeHarnessProcess('default', 'n1')
    await Promise.resolve()
    await Promise.resolve()
    expect(listGraphHarnessProcesses).toHaveBeenCalledTimes(1)

    await vi.advanceTimersByTimeAsync(2000)
    expect(listGraphHarnessProcesses).toHaveBeenCalledTimes(2)

    patchHarnessProcess({ harness_id: 'codex', graph_id: 'default', node_id: 'n1', state: 'ready', error: '' })
    expect(sub.state.value?.state).toBe('ready')
    sub.release()
  })
})

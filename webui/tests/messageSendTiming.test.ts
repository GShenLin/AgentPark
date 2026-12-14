import { effectScope, ref } from 'vue'
import { afterEach, expect, test, vi } from 'vitest'
import { emitGraph, listNodeInstanceConfigs, startGraphRunner } from '../src/api'
import { useAgentBoard } from '../src/components/agent-board/useAgentBoard'
import { beginMessageSend } from '../src/messageSendTiming'

vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  emitGraph: vi.fn(),
  listNodeInstanceConfigs: vi.fn(),
  startGraphRunner: vi.fn(),
}))

afterEach(() => {
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

test('board send waits only for admission and correlates it with browser timing', async () => {
  // These hooks stay inactive: the test exercises the explicit send, not board startup.
  vi.spyOn(console, 'warn').mockImplementation(() => {})
  const scope = effectScope()
  const board = scope.run(() => useAgentBoard({ ready: ref(false) }))!
  const refresh = Promise.withResolvers<Awaited<ReturnType<typeof listNodeInstanceConfigs>>>()
  const admission = Promise.withResolvers<Awaited<ReturnType<typeof emitGraph>>>()
  vi.mocked(listNodeInstanceConfigs).mockReturnValueOnce(refresh.promise)
  vi.mocked(emitGraph).mockReturnValueOnce(admission.promise)
  board.nodeConfigs.value.probe = { type_id: 'agent_node' } as typeof board.nodeConfigs.value.probe
  const timing = beginMessageSend()
  const prefix = `agentpark:send:${timing.traceId}:`
  const marks = () => performance.getEntriesByType('mark').filter(e => e.name.startsWith(prefix))
  try {
    const sent = board.sendNodeMessage('probe', 'test draft', timing)
    expect(marks().map(e => e.name.slice(prefix.length))).toEqual(['intent', 'request'])
    expect(emitGraph).toHaveBeenCalledWith(board.currentGraphId.value || 'default', 'probe', 'test draft', undefined, timing.traceId)
    expect(startGraphRunner).not.toHaveBeenCalled()
    expect(listNodeInstanceConfigs).not.toHaveBeenCalled()
    admission.resolve({ ok: true, queued: true, trace_id: timing.traceId })
    await sent // Must settle even with the configuration request still in flight.
    expect(listNodeInstanceConfigs).toHaveBeenCalledTimes(1)
    expect(marks().map(e => e.name.slice(prefix.length))).toEqual(['intent', 'request', 'acknowledged'])
  } finally {
    refresh.resolve({ nodes: [] })
    for (const mark of marks()) performance.clearMarks(mark.name)
    scope.stop()
  }
})

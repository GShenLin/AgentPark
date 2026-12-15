import { expect, test, vi } from 'vitest'
import { reconnectAppEventStream, startAppEventStream, subscribeAppEvents } from './useAppEventStream'

vi.mock('../api', () => ({ appEventsStreamUrl: () => '/events' }))
vi.mock('./useUserInteractions', () => ({ notifyUserInteractionGraphEvent: vi.fn() }))
vi.mock('./useWorkAlerts', () => ({ notifyWorkAlertGraphEvent: vi.fn() }))

test('a replacement server resyncs existing subscribers even with the same stream version', () => {
  const streams: Stream[] = []
  class Stream {
    constructor() { streams.push(this) }
    close = vi.fn()
    onmessage?: (event: { data: string }) => void
    snapshot() { this.onmessage?.({ data: JSON.stringify({ event: 'stream_snapshot', global_version: 4 }) }) }
  }
  vi.stubGlobal('EventSource', Stream)
  const events: unknown[] = []
  const unsubscribe = subscribeAppEvents(payload => events.push(payload.event))
  const stop = startAppEventStream()
  try {
    streams[0]!.snapshot()
    reconnectAppEventStream()
    expect(streams[0]!.close).toHaveBeenCalledOnce()
    streams[0]!.snapshot()
    streams[1]!.snapshot()
    expect(events).toEqual(['stream_snapshot', 'stream_gap', 'stream_snapshot'])
  } finally {
    unsubscribe()
    stop()
    vi.unstubAllGlobals()
  }
  expect(streams[1]!.close).toHaveBeenCalledOnce()
})

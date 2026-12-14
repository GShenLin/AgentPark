import { effectScope, nextTick, ref } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { useQueuedMessages } from './useQueuedMessages'
import { changeQueuedMessage, readMessageQueue, type MessageQueue } from '../queuedMessagesApi'

vi.mock('../queuedMessagesApi', () => ({ readMessageQueue: vi.fn(), changeQueuedMessage: vi.fn() }))
const response = (id: string): MessageQueue => ({ state: 'working', can_start_session: true, capability: { mode: 'steer', description: '引导' },
  items: [{ id, revision: 1, delivery: 'queue', message: { id, role: 'user', parts: [{ type: 'text', text: id }] } }],
})
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}
const scopes: ReturnType<typeof effectScope>[] = []
function setup(onCreatedSession?: (id: string) => void) {
  const target = ref({ base: 'server-a', graph: 'g', node: 'one' })
  const refreshKey = ref(0)
  const scope = effectScope()
  scopes.push(scope)
  const state = scope.run(() => useQueuedMessages(() => target.value, () => refreshKey.value, onCreatedSession))!
  return { target, refreshKey, state, scope }
}
const flush = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); await nextTick() }
beforeEach(() => { vi.useFakeTimers(); vi.resetAllMocks() })
afterEach(() => { scopes.splice(0).forEach(scope => scope.stop()); vi.useRealTimers() })

it('ignores an old node response after switching selections', async () => {
  const old = deferred<MessageQueue>()
  vi.mocked(readMessageQueue).mockReturnValueOnce(old.promise).mockResolvedValue(response('new'))
  const { target, state } = setup()
  target.value = { base: 'server-b', graph: 'g', node: 'two' }
  await flush()
  old.resolve(response('old')); await flush()
  expect(state.queue.value?.items[0]?.id).toBe('new')
})

it('does not apply a delayed pre-command read over an edit result', async () => {
  const stale = deferred<MessageQueue>()
  vi.mocked(readMessageQueue).mockResolvedValueOnce(response('original')).mockReturnValueOnce(stale.promise)
  vi.mocked(changeQueuedMessage).mockResolvedValue(response('edited'))
  const { state } = setup(); await flush()
  const reading = state.refresh()
  expect(await state.act('original', { action: 'edit', revision: 1, text: 'edited' })).toBe(true)
  stale.resolve(response('original')); await reading
  expect(state.queue.value?.items[0]?.id).toBe('edited')
})

it('serializes commands and keeps conflict errors while refreshing current state', async () => {
  vi.mocked(readMessageQueue).mockResolvedValue(response('current'))
  const mutation = deferred<MessageQueue>()
  vi.mocked(changeQueuedMessage).mockReturnValueOnce(mutation.promise).mockRejectedValueOnce(new Error('消息已交付'))
  const { state } = setup(); await flush()
  const first = state.act('current', { action: 'delete', revision: 1 })
  expect(await state.act('current', { action: 'send_now', revision: 1 })).toBe(false)
  mutation.resolve({ ...response('current'), items: [] }); await first
  expect(await state.act('current', { action: 'edit', revision: 1, text: 'draft' })).toBe(false)
  expect(state.error.value).toBe('消息已交付')
  expect(state.queue.value?.items[0]?.id).toBe('current')
})

it('stops polling on disposal and does not replace a new node with an old command result', async () => {
  vi.mocked(readMessageQueue).mockResolvedValue(response('current'))
  const mutation = deferred<MessageQueue>()
  vi.mocked(changeQueuedMessage).mockReturnValue(mutation.promise)
  const { target, state, scope } = setup(); await flush()
  const command = state.act('current', { action: 'send_now', revision: 1 })
  target.value = { base: 'server-a', graph: 'g', node: 'other' }; await flush()
  mutation.resolve(response('wrong')); expect(await command).toBe(false)
  expect(state.queue.value?.items[0]?.id).toBe('current')
  scope.stop()
  const calls = vi.mocked(readMessageQueue).mock.calls.length
  await vi.advanceTimersByTimeAsync(10000)
  expect(vi.mocked(readMessageQueue)).toHaveBeenCalledTimes(calls)
})

it('opens a created session only after its queue mutation succeeds', async () => {
  vi.mocked(readMessageQueue).mockResolvedValue(response('current'))
  vi.mocked(changeQueuedMessage).mockResolvedValue({ ...response('current'), items: [], created_session_id: 'new-session' })
  const opened = vi.fn()
  const { state } = setup(opened); await flush()
  expect(await state.act('current', { action: 'new_session', revision: 1 })).toBe(true)
  expect(opened).toHaveBeenCalledExactlyOnceWith('new-session')
  expect(state.queue.value?.items).toEqual([])
})

it('does not navigate a different node when a transfer response arrives late', async () => {
  vi.mocked(readMessageQueue).mockResolvedValue(response('current'))
  const mutation = deferred<MessageQueue & { created_session_id: string }>()
  vi.mocked(changeQueuedMessage).mockReturnValue(mutation.promise)
  const opened = vi.fn()
  const { state, target } = setup(opened); await flush()
  const sending = state.act('current', { action: 'new_session', revision: 1 })
  target.value = { base: 'server-a', graph: 'g', node: 'other' }; await flush()
  mutation.resolve({ ...response('current'), created_session_id: 'wrong-selection' })
  expect(await sending).toBe(false)
  expect(opened).not.toHaveBeenCalled()
})

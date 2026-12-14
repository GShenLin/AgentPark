// @vitest-environment happy-dom
import { createApp, h, nextTick, reactive, ref } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import MobileSessionHistory from '../src/mobile/MobileSessionHistory.vue'
import type { SessionScrollPosition } from '../src/composables/nodeSessionScrollPositions'
import { readSessionHistory, readSessionLive, deleteSessionHistory, stopSessionTurn, type NodeSession, type SessionLive } from '../src/nodeSessionsApi'

vi.mock('../src/nodeSessionsApi', () => ({
  readSessionHistory: vi.fn(), readSessionLive: vi.fn(), deleteSessionHistory: vi.fn(), stopSessionTurn: vi.fn(),
}))
const idle: SessionLive = { history_version: 'v1', active_turn_id: '', node_state: 'idle', unread_completion_id: null,
  live_message: '', thinking_message: '', activity_blocks: [] }
beforeEach(() => { vi.mocked(readSessionLive).mockResolvedValue(idle) })
const session: NodeSession = { id: 'selected', title: 'Chat', created_at: '', archived: false,
  title_source: 'manual', processing: false, unread_completion_id: null, read_completion_cursor: null }
const messages = [{ id: 'u1', role: 'user', parts: [{ type: 'text' as const, text: 'Question' }] }]
const dispose: (() => void)[] = []
afterEach(() => {
  dispose.splice(0).forEach(fn => fn())
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
  vi.resetAllMocks()
})
async function render() { await nextTick(); await Promise.resolve(); await nextTick() }

function mountHistory() {
  const root = document.createElement('div')
  const reader = ref<'a' | 'b'>('a')
  const readOnly = ref(false)
  const targets = { a: { graphId: 'test', nodeId: 'a' }, b: { graphId: 'test', nodeId: 'b' } }
  const positions = { a: reactive<SessionScrollPosition>({}), b: reactive<SessionScrollPosition>({}) }
  const app = createApp({ setup: () => () => h(MobileSessionHistory, {
    key: reader.value, target: targets[reader.value], session, active: true, readOnly: readOnly.value,
    scrollPosition: positions[reader.value],
  }) })
  document.body.append(root)
  app.mount(root)
  dispose.push(() => { app.unmount(); root.remove() })
  return { root, reader, readOnly, positions, feed: () => root.querySelector<HTMLElement>('.session-feed')! }
}

it('lets a writable mobile session stop its own turn while waiting for model recovery', async () => {
  vi.mocked(readSessionHistory).mockResolvedValue(messages)
  vi.mocked(readSessionLive).mockResolvedValue({ ...idle, active_turn_id: 'turn-503', node_state: 'working',
    activity_blocks: [{ id: 'network_retry:current', type: 'network_retry', status: 'in_progress', response_id: 'u1',
      label: 'Retrying', details: { reason: 'model_unavailable', max_retries: null, error: 'HTTP 503',
        attempt: 2, retry_at_ms: Date.now() + 5000 } }],
  })
  vi.mocked(stopSessionTurn).mockResolvedValue({ ok: true })
  const view = mountHistory()
  await render()
  const stop = () => view.root.querySelector<HTMLButtonElement>('.stop-node-btn')
  expect(view.feed().textContent).toContain('HTTP 503')
  view.readOnly.value = true
  await render()
  expect(stop()).toBeNull()
  view.readOnly.value = false
  await render()
  stop()!.click()
  expect(stopSessionTurn).toHaveBeenCalledExactlyOnceWith({ graphId: 'test', nodeId: 'a' }, 'selected', 'turn-503')
})

it('starts at the bottom and restores the saved offset after switching agents and reloading history', async () => {
  vi.spyOn(HTMLElement.prototype, 'scrollHeight', 'get').mockReturnValue(20600)
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(600)
  vi.mocked(readSessionHistory).mockResolvedValue(messages)
  const view = mountHistory()
  await render()
  expect(view.feed().scrollTop).toBe(20000)
  view.feed().scrollTop = 1234
  view.reader.value = 'b'
  await render()
  expect(view.feed().scrollTop).toBe(20000)
  expect(view.positions.a.top).toBe(1234)
  let finish!: (value: typeof messages) => void
  vi.mocked(readSessionHistory).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  view.reader.value = 'a'
  await render()
  expect(view.positions.a.top).toBe(1234)
  finish(messages)
  await render()
  expect(view.feed().scrollTop).toBe(1234)
})

it('shows the rail and allows confirmed turn deletion only in a writable history', async () => {
  vi.mocked(readSessionHistory).mockResolvedValue(messages)
  const view = mountHistory()
  await render()
  expect(view.root.querySelector('.turn-head')).toBeNull()
  expect(view.root.querySelectorAll('.turn-marker')).toHaveLength(1)
  const button = () => view.root.querySelector<HTMLButtonElement>('.role-user .danger-button')
  view.readOnly.value = true
  await render()
  expect(button()).toBeNull()
  view.readOnly.value = false
  await render()
  const confirm = vi.fn(() => false)
  vi.stubGlobal('confirm', confirm)
  button()!.click()
  expect(deleteSessionHistory).not.toHaveBeenCalled()
  confirm.mockReturnValue(true)
  vi.mocked(deleteSessionHistory).mockResolvedValue({ ok: true, deleted: 1, message_ids: ['u1'] })
  vi.mocked(readSessionHistory).mockResolvedValue([])
  button()!.click()
  await render()
  expect(deleteSessionHistory).toHaveBeenCalledWith({ graphId: 'test', nodeId: 'a' }, 'selected', { kind: 'turn', user_message_id: 'u1' })
  expect(view.root.querySelector('.turn-marker')).toBeNull()
})

import { beforeEach, expect, test, vi } from 'vitest'
import { listCliSessions, selectCliSession } from '../api'
import { useCliSessions } from './useCliSessions'

vi.mock('../api', () => ({ listCliSessions: vi.fn(), selectCliSession: vi.fn() }))

const fresh = {
  ok: true, supported: true, session_kind: 'codex', session_label: 'Codex', node_id: 'n', graph_id: 'g',
  active_session_id: '', is_new_session: true, sessions: [],
} satisfies Awaited<ReturnType<typeof selectCliSession>>

beforeEach(() => vi.resetAllMocks())

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

test('only a successful explicit new session requests focus, without waiting for history', async () => {
  const focus = vi.fn(), onError = vi.fn()
  const history = deferred<void>()
  const reload = vi.fn().mockResolvedValueOnce(undefined).mockReturnValueOnce(history.promise)
  const cli = useCliSessions({ getNodeId: () => 'n', getGraphId: () => 'g', onNewSession: focus, onAfterSelect: reload, onError })
  vi.mocked(listCliSessions).mockResolvedValue(fresh)
  await cli.refreshCliSessions()
  vi.mocked(selectCliSession).mockResolvedValueOnce({ ...fresh, active_session_id: 'existing', is_new_session: false })
  await cli.chooseCliSession('existing')
  const problem = new Error('Switch failed')
  vi.mocked(selectCliSession).mockRejectedValueOnce(problem)
  await cli.chooseCliSession('')
  expect(onError).toHaveBeenCalledExactlyOnceWith(problem)
  expect(focus).not.toHaveBeenCalled()

  const selection = deferred<typeof fresh>()
  vi.mocked(selectCliSession).mockReturnValueOnce(selection.promise)
  const opening = cli.chooseCliSession('')
  await cli.refreshCliSessions()
  expect(listCliSessions).toHaveBeenCalledTimes(1)
  selection.resolve(fresh)
  await Promise.resolve()
  expect(focus).toHaveBeenCalledTimes(1)
  expect(cli.cliSessionLoading.value).toBe(true)
  history.resolve()
  await opening
  expect(cli.cliSessionLoading.value).toBe(false)
})

test('a selection invalidated by leaving the view never requests focus', async () => {
  const focus = vi.fn(), reload = vi.fn()
  const cli = useCliSessions({ getNodeId: () => 'n', getGraphId: () => 'g', onNewSession: focus, onAfterSelect: reload })
  const selection = deferred<typeof fresh>()
  vi.mocked(selectCliSession).mockReturnValueOnce(selection.promise)
  const opening = cli.chooseCliSession('')
  cli.resetCliSessions()
  selection.resolve(fresh)
  await opening
  expect(focus).not.toHaveBeenCalled()
  expect(reload).not.toHaveBeenCalled()
  expect(cli.cliSessionState.value).toBeNull()
})

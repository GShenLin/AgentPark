import { beforeEach, expect, test, vi } from 'vitest'
import { getTurnAudit, listTurnAudits, type TurnAuditDetailDocument, type TurnAuditListDocument, type TurnAuditSummary } from '../../settingsApi'
import { createTurnAuditView, turnKey, useTurnAuditView } from './turnAuditView'

const server = vi.hoisted(() => ({ base: '', username: 'tester' }))
vi.mock('../../api', () => ({ getActiveApiBase: () => server.base }))
vi.mock('../../accessIdentity', () => ({ getAccessUsername: () => server.username }))
vi.mock('../../settingsApi', () => ({ getTurnAudit: vi.fn(), listTurnAudits: vi.fn() }))

beforeEach(() => {
  vi.resetAllMocks()
  server.base += '/new-test'
  server.username = 'tester'
})

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: Error) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}

function turn(id: string): TurnAuditSummary {
  return {
    trace_id: id, graph_id: 'default', node_id: 'Agent1', session_id: 'default', provider_id: 'openai',
    started_at: '2026-12-03T08:00:00+08:00', completed_at: '', status: 'running', duration_ms: null,
    error: '', question: id, answer_preview: '', tool_call_count: 0, server_tool_call_count: 0,
    file_change_count: 0, audit_completeness: 'running',
  }
}

function catalog(...turns: TurnAuditSummary[]): TurnAuditListDocument {
  return { ok: true, start_date: '2026-12-03', end_date: '2026-12-03', memories_root: '/memories',
    available_graph_ids: ['default'], available_node_ids: ['Agent1'], turns }
}

function detail(selected: TurnAuditSummary): TurnAuditDetailDocument {
  return { ok: true, turn: selected, messages: [], model_rounds: [], tool_calls: [], server_tool_calls: [],
    file_changes: [], timeline: [], token_usage: {
      input_tokens: { total: null, reported_rounds: 0 }, output_tokens: { total: null, reported_rounds: 0 },
    } }
}

test('reopening retains content while revalidating and makes the list usable before detail completes', async () => {
  const selected = turn('one')
  const firstDetail = deferred<TurnAuditDetailDocument>()
  vi.mocked(listTurnAudits).mockResolvedValueOnce(catalog(selected))
  vi.mocked(getTurnAudit).mockReturnValueOnce(firstDetail.promise)
  const view = useTurnAuditView()
  await view.loadTurns()
  expect(view.loadingList.value).toBe(false)
  expect(view.loadingDetail.value).toBe(true)
  expect(view.turns.value[0]?.trace_id).toBe('one')
  firstDetail.resolve(detail(selected))
  await firstDetail.promise

  const nextList = deferred<TurnAuditListDocument>()
  const nextDetail = deferred<TurnAuditDetailDocument>()
  vi.mocked(listTurnAudits).mockReturnValueOnce(nextList.promise)
  vi.mocked(getTurnAudit).mockReturnValueOnce(nextDetail.promise)
  const reopened = useTurnAuditView()
  expect(reopened).toBe(view)
  const refreshing = reopened.loadTurns()
  expect(reopened.catalog.value?.turns[0]?.trace_id).toBe('one')
  expect(reopened.detail.value?.turn.trace_id).toBe('one')
  nextList.resolve(catalog(selected))
  await refreshing
  expect(reopened.loadingDetail.value).toBe(true)
  expect(reopened.detail.value?.turn.trace_id).toBe('one')
  nextDetail.reject(new Error('refresh failed'))
  await nextDetail.promise.catch(() => {})
  expect(reopened.error.value).toBe('refresh failed')
  expect(reopened.detail.value?.turn.trace_id).toBe('one')
})

test('a late list response cannot replace the current scope', async () => {
  const old = deferred<TurnAuditListDocument>()
  const current = deferred<TurnAuditListDocument>()
  vi.mocked(listTurnAudits).mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
  vi.mocked(getTurnAudit).mockResolvedValue(detail(turn('current')))
  const view = createTurnAuditView()
  const oldLoad = view.loadTurns()
  view.graphId.value = 'current-graph'
  const currentLoad = view.loadTurns()
  current.resolve(catalog(turn('current')))
  await currentLoad
  old.resolve(catalog(turn('old')))
  await oldLoad
  expect(view.turns.value.map(turn => turn.trace_id)).toEqual(['current'])
  expect(getTurnAudit).toHaveBeenCalledTimes(1)
})

test('rapid selection ignores late detail responses and late errors', async () => {
  const old = deferred<TurnAuditDetailDocument>()
  const current = deferred<TurnAuditDetailDocument>()
  vi.mocked(getTurnAudit).mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
  const view = createTurnAuditView()
  const oldLoad = view.loadDetail(turn('old'))
  const currentLoad = view.loadDetail(turn('current'))
  current.resolve(detail(turn('current')))
  await currentLoad
  old.reject(new Error('old request failed'))
  await oldLoad
  expect(view.detail.value?.turn.trace_id).toBe('current')
  expect(view.selectedTurnKey.value).toBe(turnKey(turn('current')))
  expect(view.error.value).toBe('')
  expect(view.loadingDetail.value).toBe(false)
})

test('remounts share an in-flight list request for the same scope', async () => {
  const pending = deferred<TurnAuditListDocument>()
  vi.mocked(listTurnAudits).mockReturnValue(pending.promise)
  const view = useTurnAuditView()
  const loading = view.loadTurns()
  await useTurnAuditView().loadTurns()
  expect(listTurnAudits).toHaveBeenCalledTimes(1)
  pending.resolve(catalog())
  await loading
  expect(view.loadingList.value).toBe(false)
})

test('snapshots and pending responses are isolated by server and user', async () => {
  const pending = deferred<TurnAuditListDocument>()
  vi.mocked(listTurnAudits).mockReturnValue(pending.promise)
  const original = useTurnAuditView()
  const loading = original.loadTurns()
  server.base += '/another-server'
  const anotherServer = useTurnAuditView()
  expect(anotherServer.catalog.value).toBeNull()
  expect(anotherServer).not.toBe(original)
  server.username = 'another-user'
  expect(useTurnAuditView()).not.toBe(anotherServer)
  pending.resolve(catalog(turn('private')))
  await loading
  expect(original.catalog.value).toBeNull()
  expect(useTurnAuditView().catalog.value).toBeNull()
})

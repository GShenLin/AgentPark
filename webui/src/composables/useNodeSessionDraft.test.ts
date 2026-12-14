import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { effectScope } from 'vue'
import { ApiHttpError } from '../api'
import { readSessionDraft, saveSessionDraft, type SessionDraftSnapshot } from '../nodeSessionsApi'
import { useNodeSessionDraft } from './useNodeSessionDraft'

const events = vi.hoisted(() => new Set<(event: Record<string, unknown>) => void>())
vi.mock('./useAppEventStream', () => ({ subscribeAppEvents: (callback: (event: Record<string, unknown>) => void) => {
  events.add(callback)
  return () => events.delete(callback)
} }))
vi.mock('../nodeSessionsApi', () => ({ readSessionDraft: vi.fn(), saveSessionDraft: vi.fn() }))

const local = new Map<string, string>()
const remote = new Map<string, SessionDraftSnapshot>()
const scopes: ReturnType<typeof effectScope>[] = []
const target = { graphId: 'graph', nodeId: 'Agent' }
const report = vi.fn()
const empty = (revision: string | null): SessionDraftSnapshot => ({ revision, draft: { text: '', attachments: [], skills: [] } })
let version = 0

beforeEach(() => {
  local.clear(); remote.clear(); report.mockClear(); version = 0
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => local.get(key) ?? null,
    setItem: (key: string, value: string) => local.set(key, value),
    removeItem: (key: string) => local.delete(key),
  })
  vi.mocked(readSessionDraft).mockImplementation(async (_node, id) => remote.get(id) ?? empty(null))
  vi.mocked(saveSessionDraft).mockImplementation(async (_node, id, update) => {
    if (update.revision !== (remote.get(id)?.revision ?? null)) throw new ApiHttpError(409)
    const saved = { ...update, revision: String(++version) }
    remote.set(id, saved)
    return saved
  })
})
afterEach(() => { scopes.splice(0).forEach(scope => scope.stop()); vi.unstubAllGlobals() })

async function open(id: string) {
  const scope = effectScope()
  scopes.push(scope)
  const draft = scope.run(() => useNodeSessionDraft(target, id, report))!
  await vi.waitFor(() => expect(draft.ready.value).toBe(true))
  return { draft, close: () => scope.stop() }
}

test('syncs independent drafts, including attachments and skills, when closing a window', async () => {
  const { draft, close } = await open('second')
  draft.text.value = '排队前保留原样\n '
  draft.attachments.value.push({ path: 'folder/附件.txt', name: '附件', mime: 'text/plain' })
  draft.skills.value = ['knowledge']
  close()
  await vi.waitFor(() => expect(remote.get('second')?.draft).toMatchObject({ text: '排队前保留原样\n ', skills: ['knowledge'],
    attachments: [{ uri: 'folder/附件.txt', kind: 'doc', source: 'node-session' }] }))
  expect((await open('default')).draft.text.value).toBe('')
  expect((await open('second')).draft.text.value).toBe('排队前保留原样\n ')
})

test('a failed send preserves the draft; successful acceptance clears only the submitted edit', async () => {
  const { draft } = await open('default')
  draft.text.value = '发送旧内容'
  await expect(draft.submit(async () => { throw new Error('send failed') })).rejects.toThrow('send failed')
  expect(draft.text.value).toBe('发送旧内容')
  expect(await draft.submit(async (value, revision) => {
    expect(remote.get('default')?.revision).toBe(revision)
    expect(value.text).toBe('发送旧内容')
    remote.set('default', empty('consumed'))
    draft.text.value = '新编辑'
    return 'consumed'
  })).toBe(false)
  expect(draft.text.value).toBe('新编辑')
  await vi.waitFor(() => expect(remote.get('default')?.draft.text).toBe('新编辑'))
})

test('clears an open composer after server-side delivery, without restoring a consumed cached draft', async () => {
  const { draft, close } = await open('default')
  draft.text.value = '事件触发发送'
  await vi.waitFor(() => expect(remote.get('default')?.draft.text).toBe('事件触发发送'))
  remote.set('default', empty('consumed'))
  for (const callback of events) callback({ event: 'node_session_draft_changed', graph_id: target.graphId,
    node_instance_id: target.nodeId, session_id: 'default', draft_revision: 'consumed' })
  await vi.waitFor(() => expect(draft.text.value).toBe(''))
  close()
  expect((await open('default')).draft.text.value).toBe('')
})

test('a failed autosave is surfaced and can be retried without losing the draft', async () => {
  const { draft } = await open('default')
  vi.mocked(saveSessionDraft).mockRejectedValueOnce(new Error('temporarily offline'))
  draft.text.value = '未同步的草稿'
  await vi.waitFor(() => expect(draft.problem.value).toBe('temporarily offline'))
  expect(remote.has('default')).toBe(false)
  await draft.retry()
  expect(remote.get('default')?.draft.text).toBe('未同步的草稿')
  expect(draft.problem.value).toBe('')
})

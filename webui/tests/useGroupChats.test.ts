import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref, type EffectScope } from 'vue'
import type { AgentGroupChat } from '../src/groups/groupApi'
import { useGroupChats } from '../src/groups/useGroupChats'

const api = vi.hoisted(() => ({
  listChats: vi.fn(),
  renameChat: vi.fn(),
  dissolve: vi.fn(),
}))
let eventListener: ((event: Record<string, unknown>) => void) | null = null

vi.mock('../src/groups/groupApi', () => ({ groupApi: api }))
vi.mock('../src/composables/useAppEventStream', () => ({
  subscribeAppEvents: (listener: (event: Record<string, unknown>) => void) => {
    eventListener = listener
    return () => {
      if (eventListener === listener) eventListener = null
    }
  },
}))

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

function makeChat(id: string, name: string, revision = 1): AgentGroupChat {
  return {
    id,
    name,
    kind: 'chat',
    objective: '',
    knowledge_ids: [],
    bounds: null,
    leader_id: null,
    members: [{ node_id: 'a', role: '' }, { node_id: 'b', role: '' }],
    tasks: [],
    revision,
    private: false,
    dissolved: false,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  }
}

const scopes: EffectScope[] = []

function setup(initialGraph: string | null = 'alpha') {
  const graphId = ref<string | null>(initialGraph)
  const ready = ref(true)
  const errors: string[] = []
  const scope = effectScope()
  scopes.push(scope)
  const state = scope.run(() => useGroupChats({
    graphId,
    ready,
    onError: message => errors.push(message),
  }))!
  return { state, graphId, ready, errors }
}

beforeEach(() => {
  vi.resetAllMocks()
  eventListener = null
  api.listChats.mockResolvedValue({ chats: [] })
  api.dissolve.mockResolvedValue({ ok: true })
})

afterEach(() => {
  for (const scope of scopes.splice(0)) scope.stop()
})

describe('useGroupChats', () => {
  it('loads group chats newest-first and refreshes on groups_changed for the active graph', async () => {
    const older = makeChat('c1', 'Older')
    const newer = makeChat('c2', 'Newer')
    api.listChats.mockResolvedValueOnce({ chats: [older, newer] })

    const { state } = setup('alpha')
    await vi.waitFor(() => expect(state.chats.value.map(item => item.id)).toEqual(['c2', 'c1']))

    const newest = makeChat('c3', 'Newest')
    api.listChats.mockResolvedValueOnce({ chats: [older, newer, newest] })
    eventListener?.({ event: 'groups_changed', graph_id: 'other' })
    expect(api.listChats).toHaveBeenCalledTimes(1)

    eventListener?.({ event: 'groups_changed', graph_id: 'alpha' })
    await vi.waitFor(() => expect(state.chats.value.map(item => item.id)).toEqual(['c3', 'c2', 'c1']))
  })

  it('prevents stale in-flight refreshes from overwriting upserted, renamed, or dissolved chats', async () => {
    const initial = deferred<{ chats: AgentGroupChat[] }>()
    api.listChats.mockReturnValueOnce(initial.promise)

    const { state } = setup('alpha')
    const created = makeChat('c-new', 'Fresh chat')
    state.upsert('alpha', created)
    expect(state.chats.value).toEqual([created])

    initial.resolve({ chats: [] })
    await nextTick()
    expect(state.chats.value).toEqual([created])

    const renamed = makeChat('c-new', 'Renamed chat', 2)
    api.renameChat.mockResolvedValueOnce(renamed)
    await state.rename('alpha', created, 'Renamed chat')
    expect(api.renameChat).toHaveBeenCalledExactlyOnceWith('alpha', 'c-new', {
      expected_revision: 1,
      name: 'Renamed chat',
    })
    expect(state.chats.value).toEqual([renamed])

    await state.dissolve('alpha', renamed)
    expect(api.dissolve).toHaveBeenCalledExactlyOnceWith('alpha', 'c-new', 2)
    expect(state.chats.value).toEqual([])
  })

  it('ignores responses belonging to a previous graph after switching projects', async () => {
    const first = deferred<{ chats: AgentGroupChat[] }>()
    const second = deferred<{ chats: AgentGroupChat[] }>()
    api.listChats.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)

    const { state, graphId } = setup('alpha')
    graphId.value = 'beta'
    await nextTick()

    first.resolve({ chats: [makeChat('a1', 'Alpha chat')] })
    await nextTick()
    expect(state.chats.value).toEqual([])

    second.resolve({ chats: [makeChat('b1', 'Beta chat')] })
    await vi.waitFor(() => expect(state.chats.value.map(item => item.id)).toEqual(['b1']))
  })
})

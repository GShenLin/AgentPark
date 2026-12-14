import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref } from 'vue'
import { useKnowledgeSelection, type KnowledgeScope } from '../src/composables/useKnowledgeSelection'
import { loadGraphKnowledge, loadKnowledgeOptions, saveGraphKnowledge } from '../src/knowledgeSelection'
import { groupApi, type AgentGroup } from '../src/groups/groupApi'

vi.mock('../src/knowledgeSelection', () => ({
  loadKnowledgeOptions: vi.fn(), loadGraphKnowledge: vi.fn(), saveGraphKnowledge: vi.fn(),
}))
vi.mock('../src/groups/groupApi', () => ({ groupApi: { get: vi.fn(), configure: vi.fn() } }))

const effects: ReturnType<typeof effectScope>[] = []
function setup(initial: KnowledgeScope = { graphId: 'graph-a' }) {
  const scope = ref(initial), updated = vi.fn(), effect = effectScope()
  effects.push(effect)
  const state = effect.run(() => useKnowledgeSelection(() => scope.value, updated))!
  return { state, scope, updated }
}
beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(loadKnowledgeOptions).mockResolvedValue({ options: [
    { value: 'a', label: '课件', kind: 'knowledge', description: 'embedding', effective: 'next_agent_run' },
    { value: 'b', label: '论文', kind: 'knowledge', description: 'embedding', effective: 'next_agent_run' },
  ] })
  vi.mocked(loadGraphKnowledge).mockResolvedValue({ knowledge_ids: ['a'] })
})
afterEach(() => effects.splice(0).forEach(effect => effect.stop()))

describe('Graph and Group knowledge selection', () => {
  it('persists checked IDs with the expected selection and only acknowledges successful saves', async () => {
    const { state, updated } = setup()
    await state.load()
    vi.mocked(saveGraphKnowledge).mockResolvedValue({ knowledge_ids: ['a', 'b'] })
    await state.toggle('b')
    expect(saveGraphKnowledge).toHaveBeenCalledWith('graph-a', ['a'], ['a', 'b'])
    expect(state.selected.value).toEqual(['a', 'b'])
    expect(updated).toHaveBeenCalledOnce()
    vi.mocked(saveGraphKnowledge).mockRejectedValue(new Error('selection conflict'))
    await state.toggle('a')
    expect(state.selected.value).toEqual(['a', 'b'])
    expect(state.error.value).toBe('selection conflict')
    expect(state.saved.value).toBe(false)
  })

  it('retains deleted selections as unavailable and allows removing them', async () => {
    vi.mocked(loadGraphKnowledge).mockResolvedValue({ knowledge_ids: ['deleted'] })
    const { state } = setup()
    await state.load()
    expect(state.options.value.find(item => item.value === 'deleted')).toMatchObject({ status: 'unavailable', enabled: true })
    vi.mocked(saveGraphKnowledge).mockResolvedValue({ knowledge_ids: [] })
    await state.toggle('deleted')
    expect(state.selected.value).toEqual([])
  })

  it('discards responses from a previously selected graph', async () => {
    let finish!: (value: { knowledge_ids: string[] }) => void
    vi.mocked(loadGraphKnowledge).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const { state, scope } = setup()
    const first = state.load()
    scope.value = { graphId: 'graph-b' }
    await state.load()
    finish({ knowledge_ids: ['old'] })
    await first
    expect(state.selected.value).toEqual(['a'])
    expect(state.loading.value).toBe(false)
  })

  it('uses the loaded Group revision and never writes Graph selections when editing a Group', async () => {
    const group = { id: 'team', revision: 1, knowledge_ids: [] } as unknown as AgentGroup
    vi.mocked(groupApi.get).mockResolvedValue({ ...group, revision: 3, knowledge_ids: ['a'] })
    vi.mocked(groupApi.configure).mockResolvedValue({ ...group, revision: 4, knowledge_ids: ['a', 'b'] })
    const { state, scope } = setup({ graphId: 'graph-a', group })
    await state.load()
    await state.toggle('b')
    expect(groupApi.configure).toHaveBeenCalledWith('graph-a', 'team', { expected_revision: 3, knowledge_ids: ['a', 'b'] })
    expect(saveGraphKnowledge).not.toHaveBeenCalled()
    scope.value = { graphId: 'graph-a', group: { ...group, revision: 5, knowledge_ids: [] } }
    await nextTick()
    expect(state.selected.value).toEqual([])
  })
})

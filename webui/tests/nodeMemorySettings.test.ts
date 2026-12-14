import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, effectScope } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { clearNodeInstanceMemory, listCliSessions } from '../src/api'
import { useNodeMemorySettings } from '../src/composables/useNodeMemorySettings'
import { useGlobalState } from '../src/composables/useGlobalState'
import { setLocale } from '../src/i18n'
import NodeMemorySettings from '../src/components/agent-board/NodeMemorySettings.vue'
import MemoryPanelHeader from '../src/components/MemoryPanelHeader.vue'

vi.mock('../src/api', () => ({ clearNodeInstanceMemory: vi.fn(), listCliSessions: vi.fn() }))
const state = useGlobalState()
const confirm = vi.fn()
beforeEach(() => {
  vi.resetAllMocks()
  vi.stubGlobal('window', { confirm })
  setLocale('zh-CN')
  state.selectedNodeId.value = '行政'
  state.currentGraphId.value = 'board-a'
  state.memoryMode.value = 'agent'
  state.memoryText.value = 'existing memory'
  state.memoryRefreshRequest.value = 0
  vi.mocked(listCliSessions).mockResolvedValue({
    supported: false, session_kind: '', session_label: '', node_id: '行政', graph_id: 'board-a',
    active_session_id: '', is_new_session: false, sessions: [],
  })
  vi.mocked(clearNodeInstanceMemory).mockResolvedValue({ ok: true, node_id: '行政', graph_id: 'board-a', cleared_files: 1 })
})
afterEach(() => { vi.unstubAllGlobals(); setLocale('en-US') })
const target = () => ({ nodeId: '行政', graphId: 'board-a' })

describe('individual agent memory settings', () => {
  it('keeps the destructive action in a closed settings disclosure and out of the conversation header', async () => {
    const settings = await renderToString(createSSRApp(NodeMemorySettings, target()))
    expect(settings).toContain('记忆管理')
    expect(settings).toContain('清空记忆')
    expect(settings.match(/<details[^>]*>/)?.[0]).not.toMatch(/\bopen\b/)
    const header = await renderToString(createSSRApp(MemoryPanelHeader, {
      memoryTitle: '行政', memoryMeta: null, memoryMode: 'agent', isMarkdownPreview: true,
      showLineNumbers: false, isWordWrap: true, isSaving: false, graphStatus: null, closable: true,
    }))
    expect(header).not.toContain('清空记忆')
  })

  it('cancels without clearing or refreshing memory', async () => {
    confirm.mockReturnValue(false)
    const action = useNodeMemorySettings(target)
    await action.clearMemory()
    expect(clearNodeInstanceMemory).not.toHaveBeenCalled()
    expect(state.memoryText.value).toBe('existing memory')
    expect(action.busy.value).toBe(false)
  })

  it('clears only the confirmed graph/node and refreshes its displayed conversation', async () => {
    confirm.mockReturnValue(true)
    const action = useNodeMemorySettings(target)
    await action.clearMemory()
    expect(confirm).toHaveBeenCalledWith('确定清空智能体“行政”的全部记忆吗？此操作无法撤销。')
    expect(clearNodeInstanceMemory).toHaveBeenCalledExactlyOnceWith('行政', 'board-a')
    expect(state.memoryText.value).toBe('')
    expect(state.memoryRefreshRequest.value).toBe(1)
    expect(action.cleared.value).toBe(true)
  })

  it('does not confirm after the settings target changes while loading its session', async () => {
    let current = target()
    const action = useNodeMemorySettings(() => current)
    const pending = action.clearMemory()
    current = { nodeId: '财务', graphId: 'board-b' }
    await pending
    expect(confirm).not.toHaveBeenCalled()
    expect(clearNodeInstanceMemory).not.toHaveBeenCalled()
  })

  it('does not open a stale confirmation after the settings panel is unmounted', async () => {
    const scope = effectScope()
    const action = scope.run(() => useNodeMemorySettings(target))!
    const pending = action.clearMemory()
    scope.stop()
    await pending
    expect(confirm).not.toHaveBeenCalled()
    expect(clearNodeInstanceMemory).not.toHaveBeenCalled()
  })

  it('prevents duplicate requests and preserves another graph’s open memory', async () => {
    confirm.mockReturnValue(true)
    vi.mocked(clearNodeInstanceMemory).mockImplementation(async () => {
      state.currentGraphId.value = 'board-b'
      return { ok: true, node_id: '行政', graph_id: 'board-a', cleared_files: 1 }
    })
    const action = useNodeMemorySettings(target)
    await Promise.all([action.clearMemory(), action.clearMemory()])
    expect(clearNodeInstanceMemory).toHaveBeenCalledTimes(1)
    expect(state.memoryText.value).toBe('existing memory')
    expect(state.memoryRefreshRequest.value).toBe(0)
  })

  it('reports failures without clearing the displayed memory', async () => {
    confirm.mockReturnValue(true)
    vi.mocked(clearNodeInstanceMemory).mockRejectedValue(new Error('clear failed'))
    const action = useNodeMemorySettings(target)
    await action.clearMemory()
    expect(action.error.value).toBe('clear failed')
    expect(action.busy.value).toBe(false)
    expect(state.memoryText.value).toBe('existing memory')
  })

  it('describes CLI memory as the current session in the confirmation', async () => {
    const session = await listCliSessions('行政', 'board-a')
    vi.mocked(listCliSessions).mockResolvedValue({ ...session, supported: true, session_label: 'Codex' })
    confirm.mockReturnValue(false)
    await useNodeMemorySettings(target).clearMemory()
    expect(confirm).toHaveBeenCalledWith('确定清空智能体“行政”当前 Codex 会话的记忆吗？此操作无法撤销。')
  })
})

import { afterEach, describe, expect, it, vi } from 'vitest'
import { createSSRApp, h, provide, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import ConversationAgentDirectory from '../src/components/ConversationAgentDirectory.vue'
import { AgentBoardKey, type AgentBoardContext } from '../src/components/agent-board/context'
import { setLocale } from '../src/i18n'

afterEach(() => setLocale('en-US'))

describe('conversation agent directory', () => {
  it('shows names and configured skills, highlights the current agent, and does not infer skills from names', async () => {
    setLocale('zh-CN')
    const board = {
      nodes: ref([{ id: 'writer', name: '文案助手' }, { id: 'finance', name: '财务专家' }]),
      selectedNodeId: ref('writer'), currentGraphId: ref('default'),
      nodeConfigs: ref({ writer: { skills: ['documents', 'knowledge', 'documents'] }, finance: { skills: [] } }),
      refreshNodeConfig: vi.fn(), selectNode: vi.fn(),
      groups: { groups: ref([]) },
    } as unknown as AgentBoardContext
    const html = await renderToString(createSSRApp({ setup() {
      provide(AgentBoardKey, board)
      return () => h(ConversationAgentDirectory)
    } }))
    expect(html).toContain('智能体列表')
    expect(html).toContain('文案助手')
    expect(html).toContain('财务专家')
    expect(html).toContain('aria-current="true"')
    expect(html.match(/title="documents"/g)).toHaveLength(1)
    expect(html).toContain('title="knowledge"')
    expect(html).toContain('未配置技能')
    expect(html).not.toContain('财务分析')
    expect(board.refreshNodeConfig).not.toHaveBeenCalled()
  })

})

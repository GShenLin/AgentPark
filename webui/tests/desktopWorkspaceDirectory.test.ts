import { expect, it, vi } from 'vitest'
import { h } from 'vue'
import { renderToString, type SSRContext } from 'vue/server-renderer'
import DesktopWorkspaceDirectory from '../src/components/DesktopWorkspaceDirectory.vue'
import WorkspacePersonalMenu from '../src/components/WorkspacePersonalMenu.vue'
import { buildDirectoryNodeTree, indexDirectoryGroups } from '../src/composables/directoryNodeTree'
import type { AgentGroup, AgentGroupChat } from '../src/groups/groupApi'
import { setLocale, useI18n } from '../src/i18n'

vi.mock('../src/components/agent-board/NodeContextMenu.vue', () => ({ default: { render: () => null } }))

const projects = ['alpha', 'beta', 'empty'].map(id => ({ id, name: id }))
const nodes = {
  alpha: [{ id: 'shared', name: 'Alpha assistant' }],
  beta: [{ id: 'shared', name: 'Beta assistant' }],
  empty: [],
}

function renderDirectory(props: Partial<InstanceType<typeof DesktopWorkspaceDirectory>['$props']> = {}) {
  return renderToString(h(DesktopWorkspaceDirectory, {
    projects, nodes, nodeNotes: {}, nodeStates: {}, currentProjectId: null, currentNodeId: 'shared', canManage: false,
    busy: false, home: false, creatingProject: false, arrangementScope: 'test',
    activateNodeBoard: vi.fn(), renameNode: vi.fn(), renameProject: vi.fn(), deleteProject: vi.fn(),
    openProjectFolder: vi.fn(), toggleProjectPrivacy: vi.fn(), clearProjectMemory: vi.fn(),
    ...props,
  }))
}

it.each([
  ['alpha', ['Alpha assistant']],
  ['beta', ['Beta assistant']],
  ['empty', []],
  [null, []],
] as const)('renders only the nodes of the selected project %s', async (currentProjectId, expected) => {
  const html = await renderDirectory({ currentProjectId })
  expect(html.match(/(?:Alpha|Beta) assistant(?=<\/span>)/g) ?? []).toEqual(expected)
  expect(html.match(/data-directory-sort-branch="nodes"/g) ?? []).toHaveLength(expected.length)
})

it('keeps the saved desktop shortcut order when gateway and billing are in the personal menu', async () => {
  const previousLocale = useI18n().locale.value
  vi.stubGlobal('window', { localStorage: {
    getItem: () => JSON.stringify({ nodes: [], projects: [], shortcuts: ['schedule', 'skills', 'gateway', 'presets'] }),
    setItem: vi.fn(),
  } })
  try {
    setLocale('zh-CN')
    const html = await renderDirectory({ canManage: true, activeFeature: 'gateway' })
    const entries = [...html.matchAll(/<button\b[^>]*data-directory-sort-branch="shortcuts"[^>]*>.*?<\/button>/g)].map(([entry]) => entry)
    expect(entries.map(entry => entry.match(/data-directory-sort-key="([^"]+)"/)?.[1]))
      .toEqual(['schedule', 'skills', 'presets'])
    expect(html).not.toContain('网关设置')
    expect(html).not.toContain('账单明细')
  } finally {
    vi.unstubAllGlobals()
    setLocale(previousLocale)
  }
})

it('places billing, gateway and system settings in order in the desktop personal menu', async () => {
  const previousLocale = useI18n().locale.value
  try {
    setLocale('zh-CN')
    const context: SSRContext = {}
    await renderToString(h(WorkspacePersonalMenu, { canManage: true, deviceName: 'Desktop', canSwitchAccount: false }), context)
    expect(context.teleports?.body.match(/账单明细|网关设置|系统设置/g)).toEqual(['账单明细', '网关设置', '系统设置'])
  } finally {
    setLocale(previousLocale)
  }
})

it('renders grouped nodes as a leader tree with indented members while keeping ungrouped nodes at top level', async () => {
  const previousLocale = useI18n().locale.value
  try {
    setLocale('zh-CN')
    const html = await renderDirectory({
      currentProjectId: 'team',
      nodes: {
        team: [
          { id: 'leader', name: 'MF_Antigravity' },
          { id: 'solo', name: 'AP_Antigravity' },
          { id: 'member', name: '改进编程工具' },
        ],
      },
      nodeNotes: { member: '擅长编程工具开发' },
      groups: [{
        id: 'g1',
        name: 'MF_Antigravity',
        objective: '',
        knowledge_ids: [],
        bounds: null,
        leader_id: 'leader',
        members: [{ node_id: 'leader', role: '' }, { node_id: 'member', role: '' }],
        tasks: [],
        revision: 1,
        private: false,
        dissolved: false,
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
      }],
    })
    expect(html).toContain('data-directory-group-id="g1"')
    expect(html).toContain('directory-group-members')
    expect(html).toContain('组长')
    expect(html).toContain('擅长编程工具开发')
    const leaderIndex = html.indexOf('MF_Antigravity')
    const memberIndex = html.indexOf('改进编程工具')
    const soloIndex = html.indexOf('AP_Antigravity')
    expect(leaderIndex).toBeGreaterThan(-1)
    expect(memberIndex).toBeGreaterThan(leaderIndex)
    expect(soloIndex).toBeGreaterThan(memberIndex)
  } finally {
    setLocale(previousLocale)
  }
})

it('keeps every node in the top-level list while showing shared and mutual group members under each leader', async () => {
  const previousLocale = useI18n().locale.value
  const makeGroup = (id: string, name: string, leaderId: string, memberIds: string[]): AgentGroup => ({
    id,
    name,
    objective: '',
    knowledge_ids: [],
    bounds: null,
    leader_id: leaderId,
    members: memberIds.map(node_id => ({ node_id, role: '' })),
    tasks: [],
    revision: 1,
    private: false,
    dissolved: false,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  })
  const groups = [
    makeGroup('g-mf', 'MF_Antigravity', 'mf', ['mf', 'deepseek']),
    makeGroup('g-ap', 'AP_Antigravity', 'ap', ['ap', 'deepseek']),
    makeGroup('g-ds', 'DeepSeek', 'deepseek', ['deepseek', 'mf']),
  ]
  const ordered = [
    { id: 'mf', name: 'MF_Antigravity' },
    { id: 'ap', name: 'AP_Antigravity' },
    { id: 'deepseek', name: 'DeepSeek' },
    { id: 'solo', name: '独立助手' },
  ]
  const tree = buildDirectoryNodeTree(ordered, groups)
  // Every node stays at top level in its original order.
  expect(tree).toHaveLength(4)
  expect(tree.map(entry => entry.kind === 'group' ? entry.leader.id : entry.node.id)).toEqual([
    'mf', 'ap', 'deepseek', 'solo',
  ])
  expect(tree[0]!.kind).toBe('group')
  if (tree[0]!.kind === 'group') {
    expect(tree[0]!.members.map(m => m.kind === 'node' ? `${m.parentGroup?.id}:${m.node.id}` : '')).toEqual(['g-mf:deepseek'])
  }
  expect(tree[1]!.kind).toBe('group')
  if (tree[1]!.kind === 'group') {
    expect(tree[1]!.members.map(m => m.kind === 'node' ? `${m.parentGroup?.id}:${m.node.id}` : '')).toEqual(['g-ap:deepseek'])
  }
  expect(tree[2]!.kind).toBe('group')
  if (tree[2]!.kind === 'group') {
    expect(tree[2]!.members.map(m => m.kind === 'node' ? `${m.parentGroup?.id}:${m.node.id}` : '')).toEqual(['g-ds:mf'])
  }

  const index = indexDirectoryGroups(groups)
  expect(index.parentGroupsByNodeId.get('deepseek')?.map(g => g.id)).toEqual(['g-mf', 'g-ap'])
  expect(index.parentGroupsByNodeId.get('mf')?.map(g => g.id)).toEqual(['g-ds'])
  expect(index.isMemberOfLeader('deepseek', 'mf')).toBe(true)
  expect(index.isMemberOfLeader('deepseek', 'ap')).toBe(true)
  expect(index.isMemberOfLeader('mf', 'deepseek')).toBe(true)
  expect(index.isMemberOfLeader('ap', 'deepseek')).toBe(false)

  try {
    setLocale('zh-CN')
    const html = await renderDirectory({
      currentProjectId: 'org',
      nodes: { org: ordered },
      groups,
    })
    expect(html).toContain('data-directory-group-id="g-mf"')
    expect(html).toContain('data-directory-group-id="g-ap"')
    expect(html).toContain('data-directory-group-id="g-ds"')
    expect(html).toContain('data-directory-parent-group-id="g-mf"')
    expect(html).toContain('data-directory-parent-group-id="g-ap"')
    expect(html).toContain('data-directory-parent-group-id="g-ds"')
    // DeepSeek renders as a member under MF_Antigravity, under AP_Antigravity, AND at top level.
    expect(html.match(/DeepSeek(?=<\/span>)/g) ?? []).toHaveLength(3)
    // MF_Antigravity renders at top level AND as a member under DeepSeek.
    expect(html.match(/MF_Antigravity(?=<\/span>)/g) ?? []).toHaveLength(2)
  } finally {
    setLocale(previousLocale)
  }
})

it.each([
  { state: 'idle' as const, unread: false, dot: false, spinner: false, status: '' },
  { state: 'working' as const, unread: false, dot: false, spinner: true, status: '工作中' },
  { state: 'idle' as const, unread: true, dot: true, spinner: false, status: '已落盘未阅读' },
  { state: 'working' as const, unread: true, dot: true, spinner: false, status: '已落盘未阅读' },
])('prioritizes unread dot over running spinner (state=$state, unread=$unread)', async ({ state, unread, dot, spinner, status }) => {
  const previousLocale = useI18n().locale.value
  try {
    setLocale('zh-CN')
    const html = await renderDirectory({
      currentProjectId: 'alpha',
      nodeStates: { shared: state },
      nodeUnread: { shared: unread },
    })
    expect(html.includes('class="session-unread-dot"')).toBe(dot)
    expect(html.includes('class="session-spinner"')).toBe(spinner)
    expect(html).toContain(`aria-label="Alpha assistant${status ? ` · ${status}` : ''}"`)
  } finally {
    setLocale(previousLocale)
  }
})

it('renders the group chats section inside agent management with empty and populated states', async () => {
  const previousLocale = useI18n().locale.value
  try {
    setLocale('zh-CN')
    const emptyHtml = await renderDirectory({
      currentProjectId: 'alpha',
      canManage: true,
      groupChats: [],
    })
    const nodesSectionStart = emptyHtml.indexOf('class="directory-nodes"')
    const groupChatsSectionStart = emptyHtml.indexOf('data-directory-section="group-chats"')
    const dividerAfterNodes = emptyHtml.indexOf('class="directory-divider"')
    expect(nodesSectionStart).toBeGreaterThan(-1)
    expect(groupChatsSectionStart).toBeGreaterThan(nodesSectionStart)
    expect(dividerAfterNodes).toBeGreaterThan(groupChatsSectionStart)
    expect(emptyHtml).toContain('群聊')
    expect(emptyHtml).toContain('暂无群聊')
    expect(emptyHtml).toContain('aria-label="发起群聊"')

    const chat: AgentGroupChat = {
      id: 'chat-1',
      name: '群聊 · Alpha、Beta',
      kind: 'chat',
      objective: '',
      knowledge_ids: [],
      bounds: null,
      leader_id: null,
      members: [{ node_id: 'shared', role: '' }, { node_id: 'helper', role: '' }],
      tasks: [],
      revision: 1,
      private: false,
      dissolved: false,
      created_at: '2026-01-01T00:00:00Z',
      updated_at: '2026-01-01T00:00:00Z',
    }
    const populatedHtml = await renderDirectory({
      currentProjectId: 'alpha',
      currentNodeId: 'shared',
      groupChats: [chat],
      activeGroupChatId: 'chat-1',
      activeGroupChatGraphId: 'alpha',
    })
    expect(populatedHtml).toContain('data-directory-group-chat-id="chat-1"')
    expect(populatedHtml).toContain('群聊 · Alpha、Beta')
    expect(populatedHtml).not.toContain('暂无群聊')
    expect(populatedHtml).toContain('aria-current="page"')
    // Agent row must not stay active while a group chat is active.
    const nodeRowMatch = populatedHtml.match(/<button\b[^>]*aria-label="Alpha assistant"[^>]*>/)?.[0] ?? ''
    expect(nodeRowMatch).not.toContain(' active')
  } finally {
    setLocale(previousLocale)
  }
})

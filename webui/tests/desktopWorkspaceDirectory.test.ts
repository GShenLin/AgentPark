import { expect, it, vi } from 'vitest'
import { h } from 'vue'
import { renderToString, type SSRContext } from 'vue/server-renderer'
import DesktopWorkspaceDirectory from '../src/components/DesktopWorkspaceDirectory.vue'
import WorkspacePersonalMenu from '../src/components/WorkspacePersonalMenu.vue'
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

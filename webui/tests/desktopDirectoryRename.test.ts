import { afterEach, expect, it, vi } from 'vitest'
import { createRenderer, h, nextTick } from 'vue'
import DesktopWorkspaceDirectory from '../src/components/DesktopWorkspaceDirectory.vue'
import { setLocale, useI18n } from '../src/i18n'

vi.mock('../src/components/agent-board/NodeContextMenu.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/ProjectDirectoryMenu.vue', () => ({ default: { render: () => null } }))

async function flush() {
  await Promise.resolve()
  await nextTick()
  await Promise.resolve()
  await nextTick()
}

function dispatchHandler(handler: unknown, event: unknown) {
  if (Array.isArray(handler)) {
    for (const fn of handler) (fn as (e: unknown) => void)(event)
  } else if (typeof handler === 'function') {
    ;(handler as (e: unknown) => void)(event)
  } else {
    throw new Error('Expected event handler')
  }
}

type HostNode = {
  tag: string
  text: string
  children: HostNode[]
  parent?: HostNode
  props: Record<string, unknown>
  style: Record<string, string>
  focus: ReturnType<typeof vi.fn>
  select: ReturnType<typeof vi.fn>
}

function createDirectoryRenderer() {
  const makeNode = (tag: string, text = ''): HostNode => ({
    tag,
    text,
    children: [],
    props: {},
    style: { display: '' },
    focus: vi.fn(),
    select: vi.fn(),
  })
  const remove = (el: HostNode) => {
    if (el.parent) el.parent.children.splice(el.parent.children.indexOf(el), 1)
    el.parent = undefined
  }
  const renderer = createRenderer<HostNode, HostNode>({
    createElement: makeNode,
    createText: text => makeNode('#text', text),
    createComment: () => makeNode('#comment'),
    patchProp: (el, key, _old, value) => { el.props[key] = value },
    setText: (el, value) => { el.text = value },
    setElementText: (el, value) => { el.text = value; el.children = [] },
    insert(el, parent, anchor) {
      remove(el)
      const index = anchor ? parent.children.indexOf(anchor) : parent.children.length
      parent.children.splice(index, 0, el)
      el.parent = parent
    },
    remove,
    parentNode: el => el.parent ?? null,
    nextSibling: el => el.parent?.children[el.parent.children.indexOf(el) + 1] ?? null,
  })
  const walk = (el: HostNode): HostNode[] => [el, ...el.children.flatMap(walk)]
  return { makeNode, renderer, walk }
}

const projects = ['alpha', 'team'].map(id => ({ id, name: id }))
let unmount: (() => void) | undefined

afterEach(() => {
  unmount?.()
  unmount = undefined
  vi.resetAllMocks()
})

function mountDirectory(props: Partial<InstanceType<typeof DesktopWorkspaceDirectory>['$props']> = {}) {
  const { makeNode, renderer, walk } = createDirectoryRenderer()
  const renameNode = vi.fn(async () => {})
  const root = makeNode('root')
  const app = renderer.createApp({
    render: () => h(DesktopWorkspaceDirectory, {
      projects,
      nodes: { alpha: [{ id: 'shared', name: 'Alpha assistant' }] },
      nodeNotes: {},
      nodeStates: {},
      currentProjectId: 'alpha',
      currentNodeId: 'shared',
      canManage: true,
      busy: false,
      home: false,
      creatingProject: false,
      arrangementScope: 'test',
      activateNodeBoard: vi.fn(),
      renameNode,
      renameProject: vi.fn(),
      deleteProject: vi.fn(),
      openProjectFolder: vi.fn(),
      toggleProjectPrivacy: vi.fn(),
      clearProjectMemory: vi.fn(),
      ...props,
    }),
  })
  app.mount(root)
  unmount = () => app.unmount()
  return { root, walk, renameNode }
}

it.each([
  { role: 'standalone', nodeId: 'solo', label: 'AP_Antigravity', nextName: 'AP_Renamed' },
  { role: 'group leader', nodeId: 'leader', label: 'MF_Antigravity', nextName: 'Leader_Renamed' },
  { role: 'group member', nodeId: 'member', label: '改进编程工具', nextName: 'Member_Renamed' },
])('double-clicking a $role agent row starts inline rename and commits on Enter', async ({ nodeId, label, nextName }) => {
  const previousLocale = useI18n().locale.value
  setLocale('zh-CN')
  try {
    const { root, walk, renameNode } = mountDirectory({
      currentProjectId: 'team',
      currentNodeId: 'solo',
      nodes: {
        team: [
          { id: 'leader', name: 'MF_Antigravity' },
          { id: 'solo', name: 'AP_Antigravity' },
          { id: 'member', name: '改进编程工具' },
        ],
      },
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

    const button = walk(root).find(el => el.tag === 'button' && el.props['aria-label'] === label)!
    expect(button).toBeDefined()
    expect(button.props['aria-keyshortcuts']).toBe('F2')
    expect(String(button.props.title)).toContain('双击或按 F2 重命名')

    const preventDefault = vi.fn()
    dispatchHandler(button.props.onDblclick, { button: 0, preventDefault })
    await flush()

    expect(preventDefault).toHaveBeenCalledOnce()
    const input = walk(root).find(el => el.tag === 'input' && el.props['aria-label'] === '重命名')!
    expect(input).toBeDefined()
    expect(input.props.value).toBe(label)
    expect(input.focus).toHaveBeenCalledOnce()
    expect(input.select).toHaveBeenCalledOnce()

    dispatchHandler(input.props.onInput, { target: { value: ` ${nextName} ` } })
    await nextTick()
    dispatchHandler(input.props.onKeydown, {
      key: 'Enter',
      isComposing: false,
      preventDefault: vi.fn(),
      stopPropagation: vi.fn(),
    })
    await flush()

    expect(renameNode).toHaveBeenCalledExactlyOnceWith('team', nodeId, nextName)
    expect(walk(root).find(el => el.tag === 'input' && el.props['aria-label'] === '重命名')).toBeUndefined()
  } finally {
    setLocale(previousLocale)
  }
})

it('starts inline rename on F2 and ignores double-click when read-only, busy, or unmanaged', async () => {
  const previousLocale = useI18n().locale.value
  setLocale('zh-CN')
  try {
    const editable = mountDirectory({
      currentProjectId: 'alpha',
      nodes: { alpha: [{ id: 'shared', name: 'Alpha assistant' }, { id: 'locked', name: 'Locked', readonly: true }] },
    })
    const editableButton = editable.walk(editable.root).find(el => el.tag === 'button' && el.props['aria-label'] === 'Alpha assistant')!
    const lockedButton = editable.walk(editable.root).find(el => el.tag === 'button' && el.props['aria-label'] === 'Locked')!
    expect(lockedButton.props['aria-keyshortcuts']).toBeUndefined()

    dispatchHandler(lockedButton.props.onDblclick, { button: 0, preventDefault: vi.fn() })
    await flush()
    expect(editable.walk(editable.root).find(el => el.tag === 'input')).toBeUndefined()

    const preventDefault = vi.fn()
    dispatchHandler(editableButton.props.onKeydown, { key: 'F2', preventDefault })
    await flush()
    expect(preventDefault).toHaveBeenCalledOnce()
    expect(editable.walk(editable.root).find(el => el.tag === 'input' && el.props['aria-label'] === '重命名')?.props.value).toBe('Alpha assistant')
    unmount?.()

    const unmanaged = mountDirectory({ canManage: false })
    const unmanagedButton = unmanaged.walk(unmanaged.root).find(el => el.tag === 'button' && el.props['aria-label'] === 'Alpha assistant')!
    expect(unmanagedButton.props['aria-keyshortcuts']).toBeUndefined()
    dispatchHandler(unmanagedButton.props.onDblclick, { button: 0, preventDefault: vi.fn() })
    await flush()
    expect(unmanaged.walk(unmanaged.root).find(el => el.tag === 'input')).toBeUndefined()
    unmount?.()

    const busy = mountDirectory({ busy: true })
    const busyButton = busy.walk(busy.root).find(el => el.tag === 'button' && el.props['aria-label'] === 'Alpha assistant')!
    expect(busyButton.props['aria-keyshortcuts']).toBeUndefined()
    dispatchHandler(busyButton.props.onDblclick, { button: 0, preventDefault: vi.fn() })
    await flush()
    expect(busy.walk(busy.root).find(el => el.tag === 'input')).toBeUndefined()
  } finally {
    setLocale(previousLocale)
  }
})

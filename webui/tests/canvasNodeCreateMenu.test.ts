import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createRenderer, h, nextTick, ref } from 'vue'
import { getNodeTemplate, listAgentProfiles, loadGraph, type NodeInfo } from '../src/api'
import CanvasContextMenu from '../src/components/agent-board/CanvasContextMenu.vue'
import { AgentBoardKey, type AgentBoardContext } from '../src/components/agent-board/context'
import { NodeCreationProjectsKey } from '../src/components/agent-board/nodeCreationProjects'
import { setLocale } from '../src/i18n'

vi.mock('../src/api', () => ({ getNodeTemplate: vi.fn(), listAgentProfiles: vi.fn(), loadGraph: vi.fn() }))
vi.mock('../src/composables/useGlobalState', () => ({
  useGlobalState: () => ({
    providers: ref([{ id: 'image-provider', supportmode: ['image_generation'] },
      { id: 'saved-provider', supportmode: ['chat'], models: ['saved-model'], model: 'saved-model' }]), availableTools: ref([]),
    currentGraphWorkingPath: ref('C:/project/folder'),
  }),
}))
vi.mock('../src/components/agent-board/NodeConfigFields.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/ProjectCreateDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/composables/useDialogLifecycle', () => ({ useDialogLifecycle: vi.fn() }))

type Element = {
  tag: string; text: string; children: Element[]; parent?: Element; props: Record<string, unknown>
  offsetWidth: number; offsetHeight: number; focus: () => void; select: () => void
}
const element = (tag: string, text = ''): Element => ({
  tag, text, children: [], props: {}, offsetWidth: 780, offsetHeight: 520, focus() {}, select() {},
})
const body = element('body')
const renderer = createRenderer<Element, Element>({
  createElement: element, createText: text => element('#text', text), createComment: () => element('#comment'),
  patchProp: (el, key, _old, value) => { el.props[key] = value },
  setText: (el, value) => { el.text = value },
  setElementText: (el, value) => { el.text = value; el.children = [] },
  insert(el, parent, anchor) {
    if (el.parent) el.parent.children.splice(el.parent.children.indexOf(el), 1)
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, el)
    el.parent = parent
  },
  remove(el) {
    if (el.parent) el.parent.children.splice(el.parent.children.indexOf(el), 1)
    el.parent = undefined
  },
  parentNode: el => el.parent ?? null,
  nextSibling: el => el.parent?.children[el.parent.children.indexOf(el) + 1] ?? null,
  querySelector: selector => selector === '#app' ? body : null,
})
const walk = (el: Element): Element[] => [el, ...el.children.flatMap(walk)]
const text = (el: Element): string => el.text + el.children.map(text).join(' ')
const button = (root: Element, label: string) => walk(root).find(el => el.tag === 'button' && text(el).includes(label))!
const click = (el: Element) => (el.props.onClick as (event: Event) => void)(new Event('click'))
const typeList = () => walk(body).find(el => ['Agent Types', '智能体类型'].includes(String(el.props['aria-label'])))!
const settle = async () => { await nextTick(); await nextTick() }

const image: NodeInfo = { id: 'image_node', name: 'Image node', support_modes: ['image_generation'] }
const matting: NodeInfo = { id: 'image_matting_node', name: 'Image Matting', support_modes: ['image_matting'] }
const boardPoint = { x: 125, y: 550 }
let unmount: (() => void) | undefined

beforeEach(() => {
  vi.resetAllMocks()
  vi.stubGlobal('window', Object.assign(new EventTarget(), { innerWidth: 1024, innerHeight: 768 }))
  vi.stubGlobal('document', Object.assign(new EventTarget(), { documentElement: { lang: '' } }))
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
})
afterEach(() => {
  unmount?.()
  body.children = []
  setLocale('en-US')
  vi.unstubAllGlobals()
})

async function openMenu(withProjects = false, projectId: string | null = null) {
  const menu = ref<InstanceType<typeof CanvasContextMenu> | null>(null)
  const createNodeAtPosition = vi.fn().mockResolvedValue(undefined)
  const createNodeFromPalette = vi.fn().mockResolvedValue('New node')
  const currentGraphId = ref('default')
  const activate = vi.fn(async (id: string) => { currentGraphId.value = id; return true })
  const lastError = ref<string | null>(null)
  const board = {
    availableNodes: ref([image, matting, { id: 'text_node', name: 'Text node' }, { id: 'agent_node', name: 'Agent' }]),
    createNodeAtPosition, createNodeFromPalette, currentGraphId, lastError,
  }
  const app = renderer.createApp({ render: () => h(CanvasContextMenu, { ref: menu }) })
  app.provide(AgentBoardKey, board as AgentBoardContext)
  if (withProjects) {
    app.provide(NodeCreationProjectsKey, {
      projects: ref([{ id: 'default', name: 'Default' }, { id: 'other', name: 'Other' }]),
      create: vi.fn(), activate,
    })
  }
  app.mount(element('root'))
  unmount = () => app.unmount()
  menu.value!.openAt(boardPoint, projectId)
  await settle()
  return { createNodeAtPosition, createNodeFromPalette, activate, lastError }
}

async function search(value: string) {
  const input = walk(body).find(el => el.tag === 'input')!
  ;(input.props.onInput as (event: { target: { value: string } }) => void)({ target: { value } })
  await settle()
}

test('shows and searches node types without loading expert presets', async () => {
  await openMenu()
  expect(text(body)).not.toContain('Expert Presets')
  expect(listAgentProfiles).not.toHaveBeenCalled()
  expect(text(typeList())).toContain('Image generation')
  expect(text(typeList())).toContain('General')
  const dialog = walk(body).find(el => el.props['aria-label'] === 'Create Agent')!
  expect(dialog.props.role).toBe('dialog')
  expect(dialog.props['data-window-size']).toBe('form')

  await search(' IMAGE_NODE ')
  expect(text(typeList())).toContain('Image node')
  expect(text(typeList())).not.toContain('Text node')
  await search('unmatched')
  expect(text(typeList())).toContain('No matching agents.')
})

test('passes the selected support mode to creation', async () => {
  vi.mocked(getNodeTemplate).mockResolvedValue({ type_id: 'image_node', name: 'Image template', fields: { quality: 'standard' } })
  const { createNodeAtPosition } = await openMenu()
  const imageButton = button(typeList(), 'Image node')
  expect(imageButton.props.disabled).toBe(false)
  click(imageButton)
  await settle()
  expect(getNodeTemplate).toHaveBeenCalledExactlyOnceWith('image_node', { providerId: 'image-provider' })
  expect(createNodeAtPosition).toHaveBeenCalledExactlyOnceWith('image_node', 'Image template', boardPoint, { quality: 'standard' })
  expect(typeList()).toBeUndefined()
})

test('creates Agent with saved workspace defaults instead of the first provider', async () => {
  vi.mocked(getNodeTemplate).mockResolvedValue({
    type_id: 'agent_node', name: 'Agent', creation_default_fields: ['provider_id', 'model', 'thinking', 'instruction'],
    schema: { provider_id: { type: 'select' }, model: { type: 'select' }, thinking: { type: 'text' }, instruction: { type: 'text' } },
    fields: { provider_id: 'saved-provider', model: 'saved-model', thinking: 'enabled', instruction: 'default instruction' },
  })
  const { createNodeAtPosition } = await openMenu()
  click(walk(typeList()).find(el => el.tag === 'button' && el.props.title === 'agent_node')!)
  await settle()
  const dialog = walk(body).find(el => el.props.role === 'dialog')!
  click(button(dialog, 'Create Agent'))
  await settle()
  expect(createNodeAtPosition).toHaveBeenCalledWith('agent_node', expect.any(String), boardPoint, {
    provider_id: 'saved-provider', model: 'saved-model', thinking: 'enabled', instruction: 'default instruction',
  })
})

test('searches localized names and descriptions and creates a node with the localized default name', async () => {
  setLocale('zh-CN')
  vi.mocked(getNodeTemplate).mockResolvedValue({ type_id: matting.id, name: matting.name, fields: {} })
  const { createNodeAtPosition } = await openMenu()
  expect(text(typeList())).toContain('图像抠图智能体')
  expect(text(typeList())).not.toContain('智能体智能体')
  await search('图像抠图智能体')
  expect(text(typeList())).toContain('透明 PNG')
  await search('移除图像背景')
  expect(text(typeList())).toContain('透明 PNG')
  click(button(typeList(), '图像抠图'))
  await settle()
  expect(createNodeAtPosition).toHaveBeenCalledExactlyOnceWith(matting.id, '图像抠图', boardPoint, {})
})

test('opens the same dialog and defaults the node working path to the project folder', async () => {
  vi.mocked(getNodeTemplate).mockResolvedValue({
    type_id: image.id, name: 'Image template',
    schema: { quality: { type: 'text' }, working_path: { type: 'text' } }, fields: { quality: 'standard', working_path: '' },
  })
  const { createNodeAtPosition } = await openMenu()
  const picker = walk(body).find(el => el.props.role === 'dialog')!
  click(button(typeList(), 'Image node'))
  await settle()
  const dialog = walk(body).find(el => el.props.role === 'dialog')!
  expect(dialog).toBe(picker)
  expect(typeList()).toBeUndefined()
  expect(createNodeAtPosition).not.toHaveBeenCalled()
  click(button(dialog, 'Create Agent'))
  await settle()
  expect(createNodeAtPosition).toHaveBeenCalledExactlyOnceWith(image.id, 'Image template', boardPoint, {
    quality: 'standard', working_path: 'C:/project/folder',
  })
})

test('global creation requires an explicit project even when the default board is loaded', async () => {
  vi.mocked(getNodeTemplate).mockResolvedValue({
    type_id: image.id, name: 'Image template', schema: { working_path: { type: 'text' } }, fields: { working_path: '' },
  })
  vi.mocked(loadGraph).mockResolvedValue({ id: 'other', name: 'Other', working_path: 'C:/other', nodes: [], output_routes: {} })
  const { createNodeAtPosition, createNodeFromPalette, activate } = await openMenu(true)
  click(button(typeList(), 'Image node'))
  await settle()
  const select = walk(body).find(element => element.tag === 'select')!
  expect(select.props.value).toBe('')
  const dialog = walk(body).find(element => element.props.role === 'dialog')!
  expect(button(dialog, 'Create Agent').props.disabled).toBe(true)
  ;(select.props.onChange as (event: { target: { value: string } }) => void)({ target: { value: 'other' } })
  await vi.waitFor(() => expect(loadGraph).toHaveBeenCalledWith('other'))
  await vi.waitFor(() => expect(button(dialog, 'Create Agent').props.disabled).toBe(false))
  click(button(dialog, 'Create Agent'))
  await vi.waitFor(() => expect(createNodeFromPalette).toHaveBeenCalledExactlyOnceWith(image.id, 'Image template', { working_path: 'C:/other' }))
  expect(activate).toHaveBeenCalledExactlyOnceWith('other')
  expect(createNodeAtPosition).not.toHaveBeenCalled()
})

test('creation inside a project starts with that project selected', async () => {
  vi.mocked(getNodeTemplate).mockResolvedValue({
    type_id: image.id, name: 'Image template', schema: { working_path: { type: 'text' } }, fields: { working_path: '' },
  })
  await openMenu(true, 'default')
  click(button(typeList(), 'Image node'))
  await settle()
  const select = walk(body).find(element => element.tag === 'select')!
  expect(select.props.value).toBe('default')
})

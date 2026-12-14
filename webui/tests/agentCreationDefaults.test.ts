import { readFileSync } from 'node:fs'
import { compile } from '@vue/compiler-dom'
import { compileScript, parse } from '@vue/compiler-sfc'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import * as Vue from 'vue'
import { createRenderer, h, nextTick, ref } from 'vue'
import { getNodeTemplate } from '../src/api'
import Group from '../src/components/settings/AgentCreationDefaultsGroup.vue'

vi.mock('../src/api', () => ({ getNodeTemplate: vi.fn() }))
vi.mock('../src/components/ActionButton.vue', () => ({
  default: { setup: (_: unknown, { attrs, slots }: Vue.SetupContext) => () => h('button', attrs, slots.default?.()) },
}))
vi.mock('../src/components/agent-board/NodeConfigFields.vue', () => ({
  default: { props: ['fields', 'schema'], emits: ['update-field'], setup: (props: any, { emit }: Vue.SetupContext) =>
    () => h('fields', { values: props.fields, schema: props.schema, change: (key: string, value: unknown) => emit('update-field', key, value) }) },
}))
const { descriptor } = parse(readFileSync(new URL('../src/components/settings/AgentCreationDefaultsGroup.vue', import.meta.url), 'utf8'))
Group.render = new Function('Vue', compile(descriptor.template!.content, {
  mode: 'function', prefixIdentifiers: true, bindingMetadata: compileScript(descriptor, { id: 'creation-defaults' }).bindings,
}).code)(Vue)

type Host = { type: string; text: string; props: Record<string, any>; children: Host[]; parent?: Host }
const node = (type: string, text = ''): Host => ({ type, text, props: {}, children: [] })
const renderer = createRenderer<Host, Host>({
  createElement: type => node(type), createText: text => node('text', text), createComment: () => node('comment'),
  setText: (el, text) => { el.text = text }, setElementText: (el, text) => { el.text = text; el.children = [] },
  patchProp: (el, key, _prev, next) => { el.props[key] = next },
  insert(child, parent, anchor) {
    if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, child)
    child.parent = parent
  },
  remove(child) { child.parent?.children.splice(child.parent.children.indexOf(child), 1) },
  parentNode: el => el.parent || null,
  nextSibling: el => el.parent?.children[el.parent.children.indexOf(el) + 1] || null,
})
const nodes = (root: Host): Host[] => [root, ...root.children.flatMap(nodes)]
const settle = async () => { for (let i = 0; i < 12; ++i) await nextTick() }
const disposers: (() => void)[] = []
beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(getNodeTemplate).mockResolvedValue({ type_id: 'agent_node',
    schema: { instruction: { type: 'text' } }, fields: { instruction: '', thinking: 'disabled', tools: [] } })
})
afterEach(() => disposers.splice(0).forEach(dispose => dispose()))

async function mount(initial: Record<string, unknown>) {
  const value = ref(initial)
  const root = node('root')
  const app = renderer.createApp({ render: () => h(Group, { modelValue: value.value, providers: [], availableTools: [],
    'onUpdate:modelValue': next => { value.value = next } }) })
  app.provide(Vue.ssrContextKey, {})
  app.mount(root)
  disposers.push(() => app.unmount())
  await settle()
  return { root, value, editor: () => nodes(root).find(n => n.type === 'fields')! }
}

test('loads saved defaults without dirtying the settings document and keeps batched provider edits', async () => {
  const initial = { provider_id: 'saved', model: 'saved-model', thinking: 'enabled', tools: ['read'] }
  const view = await mount(initial)
  expect(getNodeTemplate).toHaveBeenCalledWith('agent_node', { providerId: 'saved', forPreset: true })
  expect(view.editor().props.values).toMatchObject(initial)
  expect(view.value.value).toEqual(initial)
  const change = view.editor().props.change
  change('provider_id', 'next')
  change('model', 'next-model')
  change('thinking', 'disabled')
  await settle()
  expect(view.value.value).toEqual({ ...initial, provider_id: 'next', model: 'next-model', thinking: 'disabled' })
  expect(getNodeTemplate).toHaveBeenLastCalledWith('agent_node', { providerId: 'next', forPreset: true })
  expect(view.editor().props.values.tools).toEqual(['read'])
})

test('reset removes saved overrides and previews built-in defaults', async () => {
  const view = await mount({ provider_id: 'saved', instruction: 'custom', tools: ['read'] })
  nodes(view.root).find(n => n.type === 'button')!.props.onClick()
  await settle()
  expect(view.value.value).toEqual({})
  expect(view.editor().props.values).toMatchObject({ instruction: '', thinking: 'disabled', tools: [] })
  expect(getNodeTemplate).toHaveBeenLastCalledWith('agent_node', { providerId: '', forPreset: true })
})

test('ignores an older schema response after switching provider', async () => {
  const view = await mount({ provider_id: 'saved' })
  let finish!: (value: any) => void
  vi.mocked(getNodeTemplate).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  view.editor().props.change('provider_id', 'slow')
  await settle()
  view.value.value = { provider_id: 'latest', model: 'latest-model' }
  await settle()
  finish({ type_id: 'agent_node', schema: { stale: {} }, fields: { model: 'stale' } })
  await settle()
  expect(view.editor().props.schema).not.toHaveProperty('stale')
  expect(view.editor().props.values.model).toBe('latest-model')
})

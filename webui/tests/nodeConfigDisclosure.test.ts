import { readFileSync } from 'node:fs'
import { compile } from '@vue/compiler-dom'
import { compileScript, parse } from '@vue/compiler-sfc'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import * as Vue from 'vue'
import { createRenderer, h, nextTick, reactive } from 'vue'
import { setLocale } from '../src/i18n'
import type { ProviderInfo } from '../src/api'

vi.mock('../src/components/ExpandableTextarea.vue', () => ({
  default: { setup: (_: unknown, { attrs }: Vue.SetupContext) => () => h('prompt-input', attrs) },
}))
vi.mock('../src/components/ProviderSelect.vue', () => ({
  default: { setup: (_: unknown, { attrs }: Vue.SetupContext) => () => h('provider-picker', attrs) },
}))
import Fields from '../src/components/agent-board/NodeConfigFields.vue'
import FormSelect from '../src/components/FormSelect.vue'

// Exercise the client component and its reactive updates with Vue's test host.
for (const [component, path] of [
  [Fields, '../src/components/agent-board/NodeConfigFields.vue'],
  [FormSelect, '../src/components/FormSelect.vue'],
] as const) {
  const { descriptor } = parse(readFileSync(new URL(path, import.meta.url), 'utf8'))
  component.render = new Function('Vue', compile(descriptor.template!.content, {
    mode: 'function', prefixIdentifiers: true,
    bindingMetadata: compileScript(descriptor, { id: path }).bindings,
  }).code)(Vue)
}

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
const text = (root: Host): string => root.text + root.children.map(text).join('')
class DetailsEventTarget { constructor(public open: boolean) {} }
let unmount: (() => void) | undefined
beforeEach(() => { setLocale('en-US'); vi.stubGlobal('HTMLDetailsElement', DetailsEventTarget) })
afterEach(() => { unmount?.(); setLocale('en-US'); vi.unstubAllGlobals() })

function mount(forPreset = false) {
  const props = reactive({
    forPreset,
    typeId: 'agent_node', resetKey: 'node-a', availableTools: [],
    providers: [
      { id: 'chat', type: 'openai', supportmode: ['chat'] },
      { id: 'image', type: 'openai', supportmode: ['image_generation'] },
    ] as ProviderInfo[],
    schema: {
      provider_id: { type: 'select' }, system_prompt: { type: 'text' },
      voice: { type: 'select', options: ['sol', 'nova'] },
      model: { type: 'select', modes: ['chat', 'image_generation'], options: [] },
    },
    fields: { provider_id: 'chat', system_prompt: '', voice: 'sol' } as Record<string, unknown>,
  })
  const root = node('root')
  const app = renderer.createApp({ render: () => h(Fields, {
    ...props,
    'onUpdate-field': (key: string, value: unknown) => { props.fields = { ...props.fields, [key]: value } },
  }) })
  app.provide(Vue.ssrContextKey, { modules: new Set() })
  app.mount(root)
  unmount = () => app.unmount()
  const groups = () => nodes(root).filter(el => el.type === 'details')
  const group = (label: string) => groups().find(el => text(el.children.find(child => child.type === 'summary')!).startsWith(label))!
  const toggle = async (label: string, open: boolean) => {
    group(label).props.onToggle({ currentTarget: new DetailsEventTarget(open) })
    await nextTick()
  }
  return { root, props, groups, group, toggle }
}

describe('node configuration disclosure state', () => {
  it('keeps all preset mode sections editable across provider changes', async () => {
    const view = mount(true)
    const label = 'Chat / Image Generation'
    const group = view.group(label)
    expect(group).toBeDefined()
    view.props.fields.provider_id = 'image'
    await nextTick()
    expect(view.group(label)).toBe(group)
  })
  it('switches labels in the mounted editor without closing groups or losing unsaved input', async () => {
    const view = mount()
    await view.toggle('Common', true)
    await view.toggle('Voice settings', true)
    const common = view.group('Common')
    const voice = view.group('Voice settings')
    nodes(view.root).find(el => el.type === 'prompt-input')!.props['onUpdate:modelValue']('未保存 draft')
    await nextTick()
    for (const locale of ['zh-CN', 'en-US', 'zh-CN'] as const) {
      setLocale(locale)
      await nextTick()
      expect(view.group(locale === 'zh-CN' ? '通用' : 'Common')).toBe(common)
      expect(view.group(locale === 'zh-CN' ? '语音设置' : 'Voice settings')).toBe(voice)
      expect(common.props.open).toBe(true)
      expect(voice.props.open).toBe(true)
      expect(view.props.fields.system_prompt).toBe('未保存 draft')
      expect(text(common)).toContain(locale === 'zh-CN' ? '系统提示词' : 'System prompt')
    }
  })

  it('starts collapsed and stays open through every prompt keystroke and refreshed field objects', async () => {
    const view = mount()
    expect(view.groups().every(el => el.props.open === false)).toBe(true)
    await view.toggle('Common', true)
    const common = view.group('Common')
    for (const value of ['你', '你好', '你好世界']) {
      nodes(view.root).find(el => el.type === 'prompt-input')!.props['onUpdate:modelValue'](value)
      await nextTick()
      expect(view.props.fields.system_prompt).toBe(value)
      expect(view.group('Common')).toBe(common)
      expect(common.props.open).toBe(true)
      expect(view.group('Voice settings').props.open).toBe(false)
    }
    view.props.fields = { ...view.props.fields }
    view.props.providers = view.props.providers.map(provider => ({ ...provider }))
    await nextTick()
    expect(common.props.open).toBe(true)
    await view.toggle('Common', false)
    view.props.fields = { ...view.props.fields, system_prompt: 'next' }
    await nextTick()
    expect(common.props.open).toBe(false)
  })

  it('preserves expanded voice and common groups when editing voice and changing provider modes', async () => {
    const view = mount()
    await view.toggle('Common', true)
    await view.toggle('Voice settings', true)
    nodes(view.group('Voice settings')).find(el => el.type === 'select')!.props.onChange({ target: { value: 'nova' } })
    await nextTick()
    expect(view.props.fields.voice).toBe('nova')
    expect(view.group('Voice settings').props.open).toBe(true)
    nodes(view.root).find(el => el.type === 'provider-picker')!.props.onChange('image')
    await nextTick()
    expect(view.group('Common').props.open).toBe(true)
    expect(view.group('Voice settings').props.open).toBe(true)
    expect(view.group('Image Generation').props.open).toBe(false)
  })

  it('renders server-provided mode groups and the saved model when the provider is unavailable', async () => {
    const view = mount()
    view.props.fields = { ...view.props.fields, provider_id: 'retired', model: 'saved-model' }
    await nextTick()

    expect(nodes(view.root).find(el => el.props.role === 'status')?.text).toContain('“retired” is unavailable')
    const group = view.group('Chat / Image Generation')
    expect(nodes(group).find(el => el.type === 'option')?.props.value).toBe('saved-model')

    nodes(view.root).find(el => el.type === 'provider-picker')!.props.onChange('image')
    await nextTick()
    expect(view.group('Image Generation')).toBeDefined()
    expect(nodes(view.root).some(el => el.props.role === 'status')).toBe(false)
  })

  it('resets groups when selecting a different node, including switching back', async () => {
    const view = mount()
    for (const id of ['node-b', 'node-a']) {
      await view.toggle('Common', true)
      await view.toggle('Voice settings', true)
      view.props.resetKey = id
      await nextTick()
      expect(view.groups().every(el => el.props.open === false)).toBe(true)
    }
  })

  it('resets groups when the node type changes', async () => {
    const view = mount()
    await view.toggle('Common', true)
    view.props.typeId = 'echo_node'
    await nextTick()
    view.props.typeId = 'agent_node'
    await nextTick()
    expect(view.groups().every(el => el.props.open === false)).toBe(true)
  })
})

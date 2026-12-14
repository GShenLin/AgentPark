import { readFileSync } from 'node:fs'
import { compile } from '@vue/compiler-dom'
import { compileScript, parse } from '@vue/compiler-sfc'
import { afterEach, expect, test, vi } from 'vitest'
import * as Vue from 'vue'
import { createRenderer, h, nextTick } from 'vue'
import { setLocale } from '../src/i18n'
import SyncCloudConnection from '../src/components/settings/SyncCloudConnection.vue'
import type { SyncCloudStatus, SyncRemote } from '../src/nodeSyncApi'

vi.mock('../src/components/ActionButton.vue', () => ({
  default: { setup: (_: unknown, { attrs, slots }: Vue.SetupContext) => () => h('button', attrs, slots.default?.()) },
}))
vi.mock('../src/components/FormTextInput.vue', () => ({
  default: { props: ['modelValue'], setup: (props: any, { attrs }: Vue.SetupContext) => () => h('input', { ...attrs, value: props.modelValue }) },
}))

const { descriptor } = parse(readFileSync(new URL('../src/components/settings/SyncCloudConnection.vue', import.meta.url), 'utf8'))
SyncCloudConnection.render = new Function('Vue', compile(descriptor.template!.content, {
  mode: 'function', prefixIdentifiers: true, bindingMetadata: compileScript(descriptor, { id: 'sync-cloud-connection' }).bindings,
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
const textOf = (root: Host): string => (root.text || '') + root.children.map(textOf).join('')
const nodes = (root: Host): Host[] => [root, ...root.children.flatMap(nodes)]
const settle = async () => { for (let i = 0; i < 12; ++i) await nextTick() }
const disposers: (() => void)[] = []
afterEach(() => disposers.splice(0).forEach(dispose => dispose()))

async function mount(status: SyncCloudStatus, remotes: SyncRemote[]) {
  setLocale('zh-CN')
  const onRefresh = vi.fn()
  const api = {
    cloudStatus: vi.fn().mockResolvedValue(status),
    cloudLogin: vi.fn(),
    cloudLogout: vi.fn(),
  } as any
  const root = node('root')
  const app = renderer.createApp({
    render: () => h(SyncCloudConnection, { api, disabled: false, remotes, onRefresh }),
  })
  app.provide(Vue.ssrContextKey, {})
  app.mount(root)
  disposers.push(() => app.unmount())
  await settle()
  return { root, api, onRefresh }
}

test('shows LAN interconnected devices cleanly when no remote authorization server is configured', async () => {
  const view = await mount(
    { connected: false, origin: '' },
    [
      { id: 'default', name: 'Default', kind: 'local', address: '127.0.0.1:8788', available: true, state: '' },
      { id: 'peer:' + 'a'.repeat(64), name: 'MacBook', kind: 'peer', connection_kind: 'lan', address: '192.168.1.20:8788', available: true, state: '已连接' },
    ],
  )
  const fullText = textOf(view.root)
  expect(fullText).toContain('互联设备')
  expect(fullText).toContain('局域网互联 1 台可用')
  expect(fullText).toContain('未配置远程授权服务器')
  // Only refresh button is rendered when no remote server is configured
  const buttons = nodes(view.root).filter(n => n.type === 'button').map(textOf)
  expect(buttons).toEqual(['刷新列表'])
})

test('unifies LAN interconnected and remote device center statuses and refreshes both', async () => {
  const view = await mount(
    { connected: false, origin: 'https://47.109.29.75' },
    [
      { id: 'peer:' + 'a'.repeat(64), name: 'MacBook', kind: 'peer', connection_kind: 'lan', address: '192.168.1.20:8788', available: true, state: '已连接' },
      { id: 'peer:' + 'b'.repeat(64), name: 'Office', kind: 'peer', connection_kind: 'cloud', address: 'https://47.109.29.75', available: true, state: '可连接' },
    ],
  )
  const fullText = textOf(view.root)
  expect(fullText).toContain('局域网互联 1 台可用')
  expect(fullText).toContain('云端配对 1 台可用')
  expect(fullText).toContain('远程设备中心未登录（https://47.109.29.75）')

  const refreshBtn = nodes(view.root).find(n => n.type === 'button' && textOf(n) === '刷新列表')!
  await refreshBtn.props.onClick()
  await settle()
  expect(view.api.cloudStatus).toHaveBeenCalledTimes(2)
  expect(view.onRefresh).toHaveBeenCalledTimes(1)
})

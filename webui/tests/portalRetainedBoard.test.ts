import { afterEach, describe, expect, it, vi } from 'vitest'
import { createRenderer, nextTick } from 'vue'
import * as Vue from 'vue'
import { readFileSync } from 'node:fs'
import { compileScript, compileTemplate, parse } from '@vue/compiler-sfc'

const state = vi.hoisted(() => ({
  mounts: 0, unmounts: 0, disconnect: (_message: string) => {},
  restore: vi.fn(async () => {}), activate: vi.fn(), suspend: vi.fn(),
}))
vi.mock('../src/portal/useBoardReconnect', () => ({ useBoardReconnect: vi.fn() }))
vi.mock('../src/portal/workerBridge', () => ({ attachBoardWorker: vi.fn(async () => () => {}) }))
vi.mock('../src/portal/prepareBoardWorker', () => ({ prepareBoardWorker: vi.fn(async () => {}) }))
vi.mock('../src/portal/PortalDevicePicker.vue', async () => {
  const { defineComponent, h } = await import('vue')
  return { default: defineComponent({
    props: ['open'],
    emits: ['update:open'],
    setup(_, { emit }) { return () => h('button', { onClick: () => emit('update:open', false) }, '关闭更换设备') },
  }) }
})
vi.mock('../src/portal/connection', () => ({ connectBoard: vi.fn(async (_id, _stun, disconnected) => {
  state.disconnect = disconnected
  return { rpc: {}, close: vi.fn(), describeTransport: async () => '已通过中继连接' }
}) }))
vi.mock('../src/App.vue', async () => {
  const { defineComponent, h, inject, onBeforeUnmount, ref } = await import('vue')
  const { cloudBoardSession } = await import('../src/portal/boardSession')
  const { cloudBoardControls } = await import('../src/portal/boardControls')
  return { __esModule: true, default: defineComponent({ setup() {
    state.mounts += 1
    const draft = ref('')
    const unregister = inject(cloudBoardSession)!.register({ restore: state.restore, activate: state.activate, suspend: state.suspend })
    const { openDevicePicker } = inject(cloudBoardControls)!
    onBeforeUnmount(() => { state.unmounts += 1; unregister() })
    return () => [
      h('textarea', { value: draft.value, onInput: (value: string) => { draft.value = value } }),
      h('button', { onClick: openDevicePicker }, '更换设备'),
    ]
  } }) }
})
import PortalRoot from '../src/portal/PortalRoot.vue'
import { connectBoard } from '../src/portal/connection'
import { deviceDirectoryPath, portalLoginPath, portalSignInUrl } from '../src/portal/portalLocation'
import { t } from '../src/i18n'
// Vitest loads SFC setup in SSR mode. Compile its real template for the custom
// renderer so lifecycle/identity assertions exercise the production branches.
const { descriptor } = parse(readFileSync(new URL('../src/portal/PortalRoot.vue', import.meta.url), 'utf8'))
const script = compileScript(descriptor, { id: 'retained-board-test' })
const template = compileTemplate({
  source: descriptor.template!.content, filename: 'PortalRoot.vue', id: 'retained-board-test',
  compilerOptions: { mode: 'function', bindingMetadata: script.bindings },
})
const Portal = { ...PortalRoot, render: new Function('Vue', template.code)(Vue) }

interface HostNode extends EventTarget { tag: string; text: string; props: Record<string, unknown>; children: HostNode[]; parent: HostNode | null }
function node(tag: string, text = ''): HostNode { return Object.assign(new EventTarget(), { tag, text, props: {}, children: [], parent: null }) }
const renderer = createRenderer<HostNode, HostNode>({
  createElement: tag => node(tag), createText: text => node('#text', text), createComment: text => node('#comment', text),
  setText: (target, text) => { target.text = text }, setElementText: (target, text) => { target.text = text; target.children = [] },
  parentNode: target => target.parent,
  nextSibling: target => target.parent?.children[target.parent.children.indexOf(target) + 1] || null,
  patchProp: (target, key, _old, value) => { target.props[key] = value },
  insert(target, parent, anchor) {
    if (target.parent) target.parent.children.splice(target.parent.children.indexOf(target), 1)
    target.parent = parent
    const index = anchor ? parent.children.indexOf(anchor) : -1
    if (index < 0) parent.children.push(target)
    else parent.children.splice(index, 0, target)
  },
  remove(target) { if (target.parent) target.parent.children.splice(target.parent.children.indexOf(target), 1); target.parent = null },
})
function find(root: HostNode, predicate: (value: HostNode) => boolean): HostNode | undefined {
  if (predicate(root)) return root
  for (const child of root.children) { const result = find(child, predicate); if (result) return result }
}
let unmount: (() => void) | undefined
afterEach(() => { unmount?.(); vi.unstubAllGlobals() })

function mountPortal() {
  const root = node('root')
  const app = renderer.createApp(Portal)
  app.provide(Vue.ssrContextKey, {})
  app.mount(root)
  unmount = () => app.unmount()
  return root
}

const peerId = 'a'.repeat(64)
const device = { peer_id: peerId, name: 'Test PC', portal_board: true, stun_urls: [] }

describe('portal retained Board', () => {
  it('keeps the same mounted chat and unsent draft through disconnect, failed restore and retry', async () => {
    vi.stubGlobal('location', { pathname: `/board/${peerId}` })
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ devices: [device], enrollments: [], bound_device_id: null })))
    const root = mountPortal()
    await vi.waitFor(() => expect(state.mounts).toBe(1))
    const input = find(root, item => item.tag === 'textarea')!
    ;(input.props.onInput as (value: string) => void)('尚未发送的输入')
    await nextTick()
    const click = (caption: string) => (find(root, item => item.tag === 'button' && item.text === caption)!.props.onClick as () => unknown)()
    await click('更换设备')
    await nextTick()
    expect(find(root, item => item.text === '关闭更换设备')).toBeDefined()
    click('关闭更换设备')
    await nextTick()
    expect(find(root, item => item.text === '关闭更换设备')).toBeUndefined()
    expect(find(root, item => item.tag === 'textarea')).toBe(input)
    expect(input.props.value).toBe('尚未发送的输入')
    expect(connectBoard).toHaveBeenCalledOnce()
    state.disconnect('network unavailable')
    await nextTick()
    expect(find(root, item => item.props.class === 'mobile-connection-recovery')).toBeDefined()
    expect(find(root, item => item.tag === 'textarea')).toBe(input)
    expect(find(root, item => item.props.class === 'board-content')?.props.inert).toBeUndefined()
    expect(find(root, item => item.props.class === 'reconnect-overlay')).toBeUndefined()
    ;(input.props.onInput as (value: string) => void)('断线期间继续输入')
    await nextTick()
    state.restore.mockRejectedValueOnce(new Error('节点已不存在或不可访问'))
    const retry = () => (find(root, item => item.tag === 'button' && item.text === '重试')!.props.onClick as () => Promise<void>)()
    await retry()
    await nextTick()
    expect(state.activate).not.toHaveBeenCalled()
    expect(state.unmounts).toBe(0)
    expect(input.props.value).toBe('断线期间继续输入')
    await retry()
    await nextTick()
    expect(find(root, item => item.props.class === 'board-content')?.props.inert).toBeUndefined()
    expect(find(root, item => item.props.class === 'mobile-connection-recovery')).toBeUndefined()
    expect(state.activate).toHaveBeenCalledOnce()
    expect(state.mounts).toBe(1)
    expect(state.unmounts).toBe(0)
    expect(input.props.value).toBe('断线期间继续输入')
    // Expiry is an inline login state, never a route replacement that loses
    // the retained application or the draft written during disconnection.
    state.disconnect('session expired')
    await nextTick()
    vi.mocked(fetch).mockResolvedValueOnce({ status: 401 } as Response)
    await retry()
    await nextTick()
    expect(find(root, item => item.props.class === 'session-login')).toBeDefined()
    expect(find(root, item => item.tag === 'textarea')).toBe(input)
    expect(input.props.value).toBe('断线期间继续输入')
    expect(state.unmounts).toBe(0)
  })
})

describe('phone browser sign-in', () => {
  const origin = 'https://devices.example'
  const code = 'signed-device-code'
  const boardPath = `/board/${peerId}`

  it('opens only the issuing computer from the scanned URL', async () => {
    vi.stubGlobal('location', new URL(portalSignInUrl(origin, code)))
    const replaceState = vi.fn()
    vi.stubGlobal('history', { state: null, replaceState })
    const request = vi.fn(async (url: string) => {
      if (url === '/portal/api/workspace-qr-login') return Response.json({ device_id: peerId })
      if (url === '/portal/api/devices') return Response.json({ devices: [device], enrollments: [], bound_device_id: peerId })
      throw new Error(`Unexpected request: ${url}`)
    })
    vi.stubGlobal('fetch', request)
    const root = mountPortal()
    expect(find(root, item => item.props.role === 'status' && item.text === t('portal.openingComputer'))).toBeDefined()
    await vi.waitFor(() => expect(find(root, item => item.tag === 'textarea')).toBeDefined())
    expect(request.mock.calls.map(([url]) => url)).toEqual(['/portal/api/workspace-qr-login', '/portal/api/devices'])
    expect(request).toHaveBeenCalledWith('/portal/api/workspace-qr-login', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ code }),
    }))
    expect(replaceState.mock.calls.map(call => call[2])).toEqual(['/', boardPath])
    expect(find(root, item => item.props.href === deviceDirectoryPath)).toBeUndefined()
  })

  it('asks for a fresh code if the scanned code has expired', async () => {
    vi.stubGlobal('location', new URL(portalSignInUrl(origin, code)))
    vi.stubGlobal('history', { state: null, replaceState: vi.fn() })
    vi.stubGlobal('fetch', vi.fn(async () => new Response(null, { status: 401 })))
    const root = mountPortal()
    await vi.waitFor(() => expect(find(root, item => item.props.role === 'alert')?.text).toBe(t('portal.invalidQr')))
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(find(root, item => item.props.href === portalLoginPath)).toBeDefined()
    expect(find(root, item => item.tag === 'form' || item.props.href === deviceDirectoryPath)).toBeUndefined()
  })
})

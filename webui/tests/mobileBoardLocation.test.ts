import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { effectScope, nextTick, ref, watch } from 'vue'

const hooks = vi.hoisted(() => ({ unmount: [] as (() => void)[] }))
const api = vi.hoisted(() => ({
  listMobilePcs: vi.fn(), listMobileGraphs: vi.fn(), listGraphProfiles: vi.fn(),
  listMobileNodes: vi.fn(), loadGraph: vi.fn(), getMobileNodeConversation: vi.fn(),
  listProviders: vi.fn(), listTools: vi.fn(), listNodes: vi.fn(), listCliSessions: vi.fn(),
}))
vi.mock('../src/api', async original => ({ ...await original<typeof import('../src/api')>(), ...api }))
vi.mock('vue', async original => ({
  ...await original<typeof import('vue')>(), onBeforeUnmount: (fn: () => void) => hooks.unmount.push(fn),
}))
vi.mock('../src/composables/useGlobalState', () => ({ useGlobalState: () => ({ nodeTriggerInputs: ref({}) }) }))

import { useMobileWorkspace } from '../src/mobile/useMobileWorkspace'
import { useMobileBoardLocation } from '../src/mobile/useMobileBoardLocation'
import type { DesktopConversationLocation } from '../src/apiTypes'

const scopes: ReturnType<typeof effectScope>[] = []
const deviceUrl = `https://cloud.example/board/${'a'.repeat(64)}`
function mount(enabled = true, desktopConversation?: DesktopConversationLocation) {
  const scope = effectScope()
  scopes.push(scope)
  return scope.run(() => {
    const workspace = useMobileWorkspace({ initialPcId: 'local' })
    const desktopEntry = desktopConversation ? { conversation: desktopConversation, startupGraphId: 'graph / 中文' } : undefined
    return { workspace, location: useMobileBoardLocation(workspace, enabled, desktopEntry) }
  })!
}
function unmount() {
  hooks.unmount.splice(0).forEach(fn => fn())
  scopes.splice(0).forEach(scope => scope.stop())
}
beforeEach(() => {
  vi.clearAllMocks()
  const location = { href: deviceUrl }
  vi.stubGlobal('window', {
    location, history: { state: { existing: true }, replaceState: vi.fn((_state, _unused, url) => { location.href = String(url) }) },
  })
  api.listMobilePcs.mockResolvedValue([{ id: 'local', name: 'Device' }])
  api.listMobileGraphs.mockResolvedValue([{ id: 'runtime', graphs: [{ id: 'graph / 中文', name: 'Graph' }] }])
  api.listGraphProfiles.mockResolvedValue([])
  api.listMobileNodes.mockResolvedValue([{ id: 'node / 中文', name: 'Node', node_event_seq: 0 }])
  api.loadGraph.mockResolvedValue({ nodes: [], output_routes: {} })
  api.getMobileNodeConversation.mockResolvedValue({ messages: [], live_version: 1 })
  api.listProviders.mockResolvedValue([])
  api.listTools.mockResolvedValue([])
  api.listNodes.mockResolvedValue([])
  api.listCliSessions.mockResolvedValue({ supported: false })
})
afterEach(() => { unmount(); vi.unstubAllGlobals() })

async function openNode() {
  const mounted = mount()
  await mounted.location.initialize()
  await mounted.workspace.selectGraph(mounted.workspace.flatGraphs.value[0]!)
  expect(mounted.workspace.error.value).toBe('')
  await mounted.workspace.selectNode(mounted.workspace.nodes.value[0]!)
  await nextTick()
  return mounted
}

describe('cloud mobile Board location', () => {
  it('resumes the exact session from the connected desktop on a fresh Board entry', async () => {
    api.listMobileNodes.mockResolvedValue([{ id: 'agent', name: 'Agent', type_id: 'agent_node', node_event_seq: 0 }])
    const { location, workspace } = mount(true, {
      graph_id: 'graph / 中文', node_id: 'agent', session_id: 'desktop-session',
    })
    await location.initialize()
    expect(location.initialized.value).toBe(true)
    expect(workspace.view.value).toBe('sessions')
    expect(workspace.selectedNode.value?.id).toBe('agent')
    expect(workspace.sessionRequest.value).toEqual({ id: 'desktop-session' })
    expect(api.getMobileNodeConversation).not.toHaveBeenCalled()
  })

  it.each(['agent_node', 'codex_node'])('opens %s at the session list without loading the default conversation', async typeId => {
    api.listMobileNodes.mockResolvedValue([{ id: 'agent', name: 'Agent', type_id: typeId, node_event_seq: 0 }])
    const current = mount()
    await current.location.initialize()
    await current.workspace.selectGraph(current.workspace.flatGraphs.value[0]!)
    await current.workspace.selectNode(current.workspace.nodes.value[0]!)
    await nextTick()
    expect(current.workspace.view.value).toBe('sessions')
    expect(current.workspace.conversation.value).toBeNull()
    expect(api.getMobileNodeConversation).not.toHaveBeenCalled()
    expect(api.listCliSessions).not.toHaveBeenCalled()

    current.workspace.suspendConnection()
    await current.workspace.resumeConnection()
    current.workspace.activateConnection()
    expect(current.workspace.view.value).toBe('sessions')
    expect(api.getMobileNodeConversation).not.toHaveBeenCalled()
    expect(api.listCliSessions).not.toHaveBeenCalled()

    unmount()
    const restored = mount()
    await restored.location.initialize()
    expect(restored.workspace.view.value).toBe('sessions')
    expect(restored.workspace.selectedNode.value?.id).toBe('agent')
    expect(api.getMobileNodeConversation).not.toHaveBeenCalled()
    restored.workspace.backToNodes()
    expect(restored.workspace.view.value).toBe('nodes')
  })

  it('opens a node-window browser link in a narrow local browser', async () => {
    const url = new URL('http://127.0.0.1:8788/')
    url.searchParams.set('graph', 'graph / 中文')
    url.searchParams.set('node', 'node / 中文')
    window.location.href = url.href
    const current = mount(false)
    await current.location.initialize()
    expect(current.workspace.error.value).toBe('')
    expect(current.workspace.selectedGraph.value?.id).toBe('graph / 中文')
    expect(current.workspace.selectedNode.value?.id).toBe('node / 中文')
    expect(current.workspace.view.value).toBe('chat')
  })
  it('retains the saved group while restoring its graph, and clears it when opening a node', async () => {
    window.location.href = `${deviceUrl}?mobile_graph=${encodeURIComponent('graph / 中文')}&mobile_group=team`
    const current = mount()
    await current.location.initialize()
    expect(current.workspace.view.value).toBe('nodes')
    expect(new URL(window.location.href).searchParams.get('mobile_group')).toBe('team')
    await current.workspace.selectNode(current.workspace.nodes.value[0]!)
    await nextTick()
    expect(new URL(window.location.href).searchParams.has('mobile_group')).toBe(false)
  })

  it('clears a saved group when returning to the graph list', async () => {
    window.location.href = `${deviceUrl}?mobile_graph=${encodeURIComponent('graph / 中文')}&mobile_group=team`
    const current = mount()
    await current.location.initialize()
    current.workspace.backToGraphs()
    await nextTick()
    expect(window.location.href).toBe(deviceUrl)
  })

  it('restores directly to chat without intermediate navigation or editor catalog requests', async () => {
    window.location.href = `${deviceUrl}?mobile_graph=${encodeURIComponent('graph / 中文')}&mobile_node=${encodeURIComponent('node / 中文')}`
    const next = mount()
    const views: string[] = []
    const stop = watch(next.workspace.view, value => views.push(value), { flush: 'sync' })
    const restoring = next.location.initialize()
    expect(next.location.restoring.value).toBe(true)
    await restoring
    expect(views).toEqual(['chat'])
    expect(next.location.restoring.value).toBe(false)
    for (const unnecessary of [api.listProviders, api.listTools, api.listNodes, api.listGraphProfiles, api.loadGraph]) {
      expect(unnecessary).not.toHaveBeenCalled()
    }
    stop()
  })

  it('keeps the current selection and conversation visible while reconnecting', async () => {
    const current = await openNode()
    const previous = current.workspace.conversation.value
    const views: string[] = []
    const stop = watch(current.workspace.view, value => views.push(value), { flush: 'sync' })
    let finish!: (value: unknown) => void
    api.getMobileNodeConversation.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    current.workspace.suspendConnection()
    const restore = current.workspace.resumeConnection()
    expect(current.workspace.loading.value).toBe(false)
    for (let i = 0; i < 8; i++) await nextTick()
    expect(current.workspace.view.value).toBe('chat')
    expect(current.workspace.conversation.value).toBe(previous)
    finish({ messages: [{ id: 'after-reconnect' }], live_version: 3 })
    await restore
    expect(current.workspace.conversation.value?.messages[0]?.id).toBe('after-reconnect')
    expect(views).toEqual([])
    stop()
  })

  it('honors navigation during background restoration instead of reopening the old chat', async () => {
    const current = await openNode()
    let finish!: (value: unknown) => void
    api.getMobileNodeConversation.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    current.workspace.suspendConnection()
    const restore = current.workspace.resumeConnection()
    for (let i = 0; i < 8; i++) await nextTick()
    current.workspace.backToNodes()
    finish({ messages: [{ id: 'old-page-result' }], live_version: 3 })
    await restore
    expect(current.workspace.view.value).toBe('nodes')
    expect(current.workspace.selectedNode.value).toBeNull()
    expect(current.workspace.conversation.value).toBeNull()
  })

  it('rejects a missing reconnect destination without clearing the existing page', async () => {
    const current = await openNode()
    const previous = current.workspace.conversation.value
    current.workspace.suspendConnection()
    api.listMobileNodes.mockResolvedValue([])
    await expect(current.workspace.resumeConnection()).rejects.toThrow('agent is missing or inaccessible')
    expect(current.workspace.view.value).toBe('chat')
    expect(current.workspace.conversation.value).toBe(previous)
  })

  it('restores the exact graph and node with fresh messages after the Board is destroyed', async () => {
    await openNode()
    const saved = window.location.href
    expect(new URL(saved).searchParams.get('mobile_node')).toBe('node / 中文')
    unmount()
    api.getMobileNodeConversation.mockResolvedValue({ messages: [{ id: 'new-message' }], live_version: 2 })
    const next = mount()
    await next.location.initialize()
    expect(next.workspace.view.value).toBe('chat')
    expect(next.workspace.selectedGraph.value?.id).toBe('graph / 中文')
    expect(next.workspace.selectedNode.value?.id).toBe('node / 中文')
    expect(next.workspace.conversation.value?.messages[0]?.id).toBe('new-message')
    expect(window.location.href).toBe(saved)
  })

  it('records back navigation so reconnecting does not reopen the previous node', async () => {
    const current = await openNode()
    current.workspace.backToNodes()
    await nextTick()
    expect(new URL(window.location.href).searchParams.has('mobile_node')).toBe(false)
    unmount()
    const next = mount()
    await next.location.initialize()
    expect(next.workspace.view.value).toBe('nodes')
    next.workspace.backToGraphs()
    await nextTick()
    expect(window.location.href).toBe(deviceUrl)
  })

  it('keeps the original destination when restoration fails and is unmounted again', async () => {
    await openNode()
    unmount()
    const saved = window.location.href
    api.listMobileNodes.mockRejectedValueOnce(new Error('Connection lost'))
    const next = mount()
    await next.location.initialize()
    expect(next.workspace.error.value).toBe('Connection lost')
    unmount()
    expect(window.location.href).toBe(saved)
    const retry = mount()
    await retry.location.initialize()
    expect(retry.workspace.view.value).toBe('chat')
  })

  it.each(['graph', 'node'])('reports a missing %s without choosing another destination', async missing => {
    await openNode()
    unmount()
    if (missing === 'graph') api.listMobileGraphs.mockResolvedValue([{ id: 'runtime', graphs: [] }])
    else api.listMobileNodes.mockResolvedValue([])
    const next = mount()
    await next.location.initialize()
    expect(next.workspace.error.value).toContain('missing or inaccessible')
    expect(next.workspace.selectedNode.value).toBeNull()
  })

  it('does not carry a position over to another device URL', async () => {
    await openNode()
    unmount()
    window.location.href = `https://cloud.example/board/${'b'.repeat(64)}`
    const next = mount()
    await next.location.initialize()
    expect(next.workspace.view.value).toBe('graphs')
  })

  it('does not continue restoring a node after unmount during the initial request', async () => {
    await openNode()
    unmount()
    const saved = window.location.href
    let finish!: (value: unknown) => void
    api.listMobilePcs.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const next = mount()
    const loading = next.location.initialize()
    unmount()
    api.getMobileNodeConversation.mockClear()
    finish([{ id: 'local', name: 'Device' }])
    await loading
    expect(api.getMobileNodeConversation).not.toHaveBeenCalled()
    expect(window.location.href).toBe(saved)
  })
})

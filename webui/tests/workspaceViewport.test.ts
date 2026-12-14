import { afterEach, describe, expect, it, vi } from 'vitest'
import { createRenderer, nextTick } from 'vue'
import * as Vue from 'vue'
import { compile } from '@vue/compiler-dom'
import { compileScript, parse } from '@vue/compiler-sfc'
import { readFileSync } from 'node:fs'
import type { UserInteractionRequest } from '../src/apiTypes'

const { activeRequest, acknowledgeInteraction } = await vi.hoisted(async () => {
  const { shallowRef } = await import('vue')
  return {
    activeRequest: shallowRef<UserInteractionRequest | null>(null),
    acknowledgeInteraction: vi.fn(),
  }
})

vi.mock('../src/api', () => ({
  getAccessStatus: async () => ({ username_required: false, is_developer: false }),
  loadWorkspaceBootstrap: async () => ({
    access: { is_developer: false }, user_interactions: [],
    theme: { data: {}, active_preset_id: '' }, mobile_pcs: [{ id: 'local', name: 'Device' }],
  }),
  listMobilePcs: async () => [],
  listFiles: vi.fn(),
}))
vi.mock('../src/accessIdentity', () => ({ setAccessUsername: vi.fn() }))
vi.mock('../src/theme', () => ({ applyThemeConfig: vi.fn(), applyViewportTheme: vi.fn(), applyWorkspaceTheme: vi.fn() }))
vi.mock('../src/i18n', () => ({ t: (key: string) => key }))
vi.mock('../src/composables/useAppEventStream', () => ({ startAppEventStream: () => vi.fn() }))
vi.mock('../src/composables/useUserInteractions', () => ({
  primeUserInteractions: vi.fn(), useUserInteractions: () => ({ activeRequest }),
}))
vi.mock('../src/composables/useWorkAlerts', () => ({
  initializeWorkAlertAudio: () => vi.fn(), acknowledgeUserInteractionAlert: acknowledgeInteraction,
}))
vi.mock('../src/DesktopWorkspace.vue', () => ({ default: { template: '<desktop-workspace />' } }))
vi.mock('../src/mobile/MobileWorkspace.vue', () => ({ default: { template: '<mobile-workspace />' } }))
vi.mock('../src/mobile/MobileUserInteractionDrawer.vue', () => ({ default: { template: '<mobile-interactions />' } }))
vi.mock('../src/components/UserInteractionDialog.vue', () => ({ default: { template: '<desktop-interactions />' } }))
vi.mock('../src/components/AccessUsernameDialog.vue', () => ({ default: { template: '<access-dialog />' } }))
vi.mock('../src/components/WorkAlertToast.vue', () => ({ default: { template: '<alerts />' } }))

import App from '../src/App.vue'
import { applyViewportTheme } from '../src/theme'
import { updateWorkspacePreferences } from '../src/workspacePreferences'

// Vitest's Node transform emits the SSR template; compile the same SFC template
// for the client renderer to exercise reactive viewport switches as well.
const { descriptor } = parse(readFileSync(new URL('../src/App.vue', import.meta.url), 'utf8'))
const bindings = compileScript(descriptor, { id: 'viewport-test' }).bindings
App.render = new Function('Vue', compile(descriptor.template!.content, {
  mode: 'function', prefixIdentifiers: true, bindingMetadata: bindings,
}).code)(Vue)

// A Vue host for testing the real App's component selection without a browser.
type HostNode = { type: string; children: HostNode[]; parent?: HostNode }
const node = (type: string): HostNode => ({ type, children: [] })
const createElement = vi.fn(node)
const renderer = createRenderer<HostNode, HostNode>({
  createElement, createText: () => node('text'), createComment: () => node('comment'),
  setText() {}, setElementText() {}, patchProp() {},
  insert(child, parent, anchor) {
    if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, child)
    child.parent = parent
  },
  remove(child) { child.parent?.children.splice(child.parent.children.indexOf(child), 1) },
  parentNode: (child) => child.parent || null,
  nextSibling: (child) => child.parent?.children[child.parent.children.indexOf(child) + 1] || null,
})
function types(root: HostNode): string[] { return [root.type, ...root.children.flatMap(types)] }
async function settle() {
  for (let i = 0; i < 8; i++) await nextTick()
}
let unmount: (() => void) | undefined
afterEach(() => {
  unmount?.()
  activeRequest.value = null
  acknowledgeInteraction.mockClear()
  createElement.mockClear()
  vi.unstubAllGlobals()
})

describe('shared workspace viewport routing', () => {
  it.each([false, true])('uses the existing mobile UI and drawer on a phone (cloud=%s)', async (cloud) => {
    const media = { matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }
    vi.stubGlobal('window', { location: { pathname: cloud ? `/board/${'a'.repeat(64)}` : '/', search: '' },
      matchMedia: () => media, localStorage: { setItem: vi.fn() } })
    const document = Object.assign(new EventTarget(), {
      title: '', querySelector: () => cloud ? {} : null, visibilityState: 'hidden', documentElement: { dataset: {} },
    })
    vi.stubGlobal('document', document)
    const root = node('root')
    const app = renderer.createApp(App)
    app.provide(Vue.ssrContextKey, { modules: new Set() })
    app.mount(root)
    unmount = () => app.unmount()
    await settle()
    expect(types(root)).toContain('mobile-workspace')
    expect(types(root)).toContain('mobile-interactions')
    expect(createElement.mock.calls.map(([type]) => type)).not.toContain('desktop-workspace')
    updateWorkspacePreferences({ mobileSkin: 'noir-gold' })
    await settle()
    expect(applyViewportTheme).toHaveBeenLastCalledWith(expect.objectContaining({ active_preset_id: 'noir-gold' }))

    activeRequest.value = { id: 'first', status: 'pending', schema: { title: 'First request', fields: [] } }
    await settle()
    expect(acknowledgeInteraction).not.toHaveBeenCalled()
    document.visibilityState = 'visible'
    document.dispatchEvent(new Event('visibilitychange'))
    expect(acknowledgeInteraction).toHaveBeenCalledExactlyOnceWith('first')

    // Rotating/resizing into desktop mode reuses the already loaded bootstrap.
    media.matches = false
    media.addEventListener.mock.calls[0]![1]()
    await settle()
    expect(types(root)).toContain('desktop-workspace')
    expect(types(root)).not.toContain('mobile-workspace')
    expect(applyViewportTheme).toHaveBeenLastCalledWith(undefined)
    updateWorkspacePreferences({ mobileSkin: 'computer' })
    activeRequest.value = { id: 'next', status: 'pending', schema: { title: 'Next request', fields: [] } }
    await settle()
    expect(acknowledgeInteraction.mock.calls).toEqual([['first'], ['next']])
  })
})

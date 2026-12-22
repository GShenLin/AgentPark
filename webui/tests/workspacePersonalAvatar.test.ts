import { createRenderer, defineComponent, h, nextTick, ref } from 'vue'
import { afterEach, expect, test, vi } from 'vitest'
import WorkspacePersonalMenu from '../src/components/WorkspacePersonalMenu.vue'
import type { ChatAvatar } from '../src/deviceChatApi'

type Profile = { avatar: ChatAvatar }
const { profile } = vi.hoisted(() => ({ profile: vi.fn<() => Promise<Profile>>() }))
vi.mock('../src/deviceChatApi', () => ({ deviceChatApi: () => ({ profile }) }))

type HostNode = { tag: string; children: HostNode[]; props: Record<string, unknown>; parent?: HostNode }
const element = (tag: string): HostNode => ({ tag, children: [], props: {} })
const body = element('body')
function remove(node: HostNode) {
  if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
  node.parent = undefined
}
const renderer = createRenderer<HostNode, HostNode>({
  createElement: element,
  createText: () => element('#text'),
  createComment: () => element('#comment'),
  setText() {},
  setElementText() {},
  patchProp(node, key, _old, value) { node.props[key] = value },
  insert(node, parent, anchor) {
    remove(node)
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node)
    node.parent = parent
  },
  remove,
  parentNode: node => node.parent ?? null,
  nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
  querySelector: selector => selector === 'body' ? body : null,
})

let unmount: (() => void) | undefined
afterEach(() => {
  unmount?.()
  unmount = undefined
  vi.resetAllMocks()
  vi.unstubAllGlobals()
})

test.each([true, false])('restores the saved sidebar avatar without opening the menu (authorized at mount: %s)', async initiallyAllowed => {
  vi.stubGlobal('window', new EventTarget())
  const response = Promise.withResolvers<Profile>()
  profile.mockReturnValue(response.promise)
  const canManage = ref(initiallyAllowed)
  const root = element('root')
  const app = renderer.createApp(defineComponent({
    setup: () => () => h(WorkspacePersonalMenu, { canManage: canManage.value, deviceName: 'Desktop', canSwitchAccount: false }),
  }))
  app.mount(root)
  unmount = () => app.unmount()
  expect(profile).toHaveBeenCalledTimes(initiallyAllowed ? 1 : 0)

  canManage.value = true
  await nextTick()
  const button = root.children.find(child => child.tag === 'button')!
  const avatar = () => button.children.find(child => String(child.props.class).includes('device-chat-avatar'))
  expect(button.props['aria-expanded']).toBe(false)
  expect(avatar()?.props.class).toContain('is-loading')
  expect(profile).toHaveBeenCalledOnce()

  response.resolve({ avatar: 'wave' })
  await response.promise
  await nextTick()
  expect(avatar()?.props.class).not.toContain('is-loading')
  expect(avatar()?.props.style).toMatchObject({ backgroundPosition: '50% 100%' })
  expect(button.props['aria-expanded']).toBe(false)
})

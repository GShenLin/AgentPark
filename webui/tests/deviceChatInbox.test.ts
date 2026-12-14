import { createRenderer, defineComponent, h, nextTick } from 'vue'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import DeviceChatInbox from '../src/components/device-chat/DeviceChatInbox.vue'
import type { ChatDirectory, ChatInbox, ChatRoom } from '../src/deviceChatApi'

const api = vi.hoisted(() => ({ inbox: vi.fn(), unread: vi.fn(), directory: vi.fn(), openRoom: vi.fn(), deleteRoom: vi.fn() }))
vi.mock('../src/deviceChatApi', () => ({
  deviceChatApi: () => api, chatName: (_: unknown, id: string) => id, chatTitle: (_: unknown, room: ChatRoom) => room.name,
  MAX_CHAT_TARGETS: 16,
  DeviceChatUnavailableError: class extends Error {},
}))
vi.mock('../src/components/ConversationWindow.vue', () => ({
  default: defineComponent({ emits: ['close'], setup(_, { slots, emit }) {
    return () => h('div', [h('button', { onClick: () => emit('close') }, '关闭'), slots.default?.()])
  } }),
}))
vi.mock('../src/components/device-chat/DeviceChatConversation.vue', () => ({
  default: defineComponent({ props: ['roomId', 'managingGroup', 'active', 'compact', 'directory'], emits: ['backToList'], setup(props, { emit }) {
    return () => h('section', {
      'data-room': props.roomId,
      'data-avatar': props.directory?.avatars?.[props.directory.me],
      'data-managing-group': props.managingGroup,
    }, [
      props.compact ? h('button', { onClick: () => emit('backToList') }, '返回列表') : null,
    ])
  } }),
}))
type Element = EventTarget & { tag: string; text: string; props: Record<string, unknown>; children: Element[]; parent?: Element; style: { display: string }; checked: boolean; value?: unknown }
const el = (tag: string, text = ''): Element => Object.assign(new EventTarget(), {
  tag, text, props: {}, children: [], style: { display: '' }, checked: false,
  offsetWidth: 150, offsetHeight: 80, getBoundingClientRect: () => ({ left: 0, top: 0, bottom: 44, width: 800, height: 600 }),
  focus: () => {},
})
function remove(node: Element) {
  if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
  node.parent = undefined
}
const renderer = createRenderer<Element, Element>({
  createElement: el, createText: text => el('#text', text), createComment: text => el('#comment', text),
  setText: (node, text) => { node.text = text }, setElementText: (node, text) => { node.text = text; node.children = [] },
  patchProp: (node, key, _, value) => { node.props[key] = value; if (key === 'value') node.value = value },
  insert(node, parent, anchor) {
    remove(node)
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node)
    node.parent = parent
  },
  remove, parentNode: node => node.parent ?? null,
  nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
})
const walk = (node: Element): Element[] => [node, ...node.children.flatMap(walk)]
const text = (node: Element): string => node.text + node.children.map(text).join('')
const roomList = (...ids: string[]): ChatInbox => ({ unread: 0, next_before: null,
  rooms: ids.map(id => ({ room: { id, name: id, members: [], revision: 1, owner_key: '', can_manage: false }, unread: 0, latest: null })),
})
let app: ReturnType<typeof renderer.createApp>
let root: Element
let mediaQuery: EventTarget & { matches: boolean }
const find = (predicate: (node: Element) => boolean) => walk(root).find(predicate)
const chat = () => find(node => node.props['data-room'] !== undefined)?.props['data-room']
const sidebar = () => find(node => node.tag === 'nav')
const row = (name: string) => find(node => node.props.class === 'device-chat-room-row' && node.props.title === name)!
function rowEvent(name: string, handler: string, type: string, properties: Record<string, unknown>) {
  const node = row(name)
  expect(node).toBeDefined()
  const event = Object.assign(new Event(type, { cancelable: true }), properties)
  Object.defineProperty(event, 'currentTarget', { value: node })
  ;(node.props[handler] as (event: Event) => void)(event)
}
async function click(label: string) {
  const node = find(node => node.tag === 'button' && (text(node).includes(label) || node.props['aria-label'] === label))
  expect(node, label).toBeDefined()
  ;(node!.props.onClick as (event: Event) => void)(new Event('click'))
  await nextTick()
  await nextTick()
}

function mountInbox(iconOnly = false) {
  root = el('root')
  app = renderer.createApp(DeviceChatInbox, { iconOnly })
  app.mount(root)
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.resetAllMocks()
  mediaQuery = Object.assign(new EventTarget(), { matches: false })
  vi.stubGlobal('window', Object.assign(new EventTarget(), { matchMedia: vi.fn(() => mediaQuery) }))
  vi.stubGlobal('document', Object.assign(new EventTarget(), { visibilityState: 'visible', querySelector: () => null }))
  api.inbox.mockResolvedValue(roomList('recent', 'older'))
  api.unread.mockResolvedValue({ unread: 0 })
  api.directory.mockResolvedValue({ me: 'local', ready: true, devices: [{ peer_id: 'desktop', name: 'Desktop', online: true }] })
  mountInbox()
})
afterEach(() => { app.unmount(); vi.unstubAllGlobals(); vi.useRealTimers() })

async function resize(compact: boolean) {
  mediaQuery.matches = compact
  mediaQuery.dispatchEvent(Object.assign(new Event('change'), { matches: compact }))
  await nextTick()
}

test('keeps the unread count and briefly pulses for a new arrival already read between polls', async () => {
  const launch = () => find(node => node.tag === 'button' && text(node).includes('设备消息'))
  api.unread.mockResolvedValue({ unread: 2, latest_received: 8 })
  await vi.advanceTimersByTimeAsync(2000)
  expect(launch()?.props['aria-label']).toBe('设备消息，2 条未读')
  expect(launch()?.props.class).toContain('device-chat-attention')
  api.unread.mockResolvedValue({ unread: 0, latest_received: 9 })
  await vi.advanceTimersByTimeAsync(2000)
  expect(launch()?.props['aria-label']).toBe('设备消息')
  expect(launch()?.props.class).toContain('device-chat-attention')
  await vi.advanceTimersByTimeAsync(4200)
  expect(launch()?.props.class).not.toContain('device-chat-attention')
})

test('updates the mobile red dot on resume and keeps it until the inbox has no unread messages', async () => {
  app.unmount()
  mediaQuery.matches = true
  mountInbox(true)
  await vi.advanceTimersByTimeAsync(0)
  const dot = () => find(node => node.props.class === 'device-chat-launch-dot')
  expect(dot()).toBeUndefined()

  api.unread.mockResolvedValue({ unread: 2, latest_received: 9 })
  document.dispatchEvent(new Event('visibilitychange'))
  await vi.advanceTimersByTimeAsync(0)
  const button = find(node => node.props['aria-label'] === '设备消息，2 条未读')
  expect(button?.props.class).not.toContain('device-chat-attention')
  expect(dot()).toBeDefined()
  expect(find(node => node.props.class === 'device-chat-launch-count')).toBeUndefined()

  api.inbox.mockResolvedValue({ ...roomList('recent'), unread: 2, latest_received: 9 })
  await click('设备消息，2 条未读')
  expect(dot()).toBeDefined()

  api.inbox.mockResolvedValue({ ...roomList('recent'), latest_received: 10 })
  await vi.advanceTimersByTimeAsync(2000)
  expect(dot()).toBeUndefined()
  expect(find(node => node.props['aria-label'] === '设备消息')).toBeDefined()
})

test('opens an unread conversation before a more recent conversation with no unread messages', async () => {
  const inbox = roomList('recent', 'unread')
  inbox.rooms[1]!.unread = 1
  api.inbox.mockResolvedValue(inbox)
  await click('设备消息')
  expect(chat()).toBe('unread')
})

test('opens the recent conversation alongside the sidebar and never changes the chosen room during polling', async () => {
  await click('设备消息')
  expect(chat()).toBe('recent')
  expect(text(sidebar()!)).toContain('older')
  await click('older')
  api.inbox.mockResolvedValue(roomList('incoming', 'recent', 'older'))
  await vi.advanceTimersByTimeAsync(4000)
  expect(chat()).toBe('older')
  expect(text(sidebar()!)).toContain('incoming')
  await click('关闭')
  await click('设备消息')
  expect(chat()).toBe('incoming')
})

test('on a narrow screen opens the list first and switches between full-width views', async () => {
  await resize(true)
  await click('设备消息')
  expect(chat()).toBeUndefined()
  expect(sidebar()?.style.display).not.toBe('none')
  await click('older')
  expect(chat()).toBe('older')
  expect(sidebar()?.style.display).toBe('none')
  await resize(false)
  expect(chat()).toBe('older')
  expect(sidebar()?.style.display).not.toBe('none')
  await resize(true)
  await click('返回列表')
  expect(chat()).toBeUndefined()
  expect(sidebar()?.style.display).not.toBe('none')
  await vi.advanceTimersByTimeAsync(4000)
  expect(chat()).toBeUndefined()
  await click('发起聊天')
  expect(sidebar()?.style.display).toBe('none')
  expect(text(root)).toContain('选择目标设备')
  await click('返回')
  expect(sidebar()?.style.display).not.toBe('none')
})

test('offers new chat in the same layout even when there are no conversations', async () => {
  api.inbox.mockResolvedValue(roomList())
  await click('设备消息')
  expect(chat()).toBeUndefined()
  expect(text(sidebar()!)).toContain('暂无会话')
  expect(text(root)).toContain('点击「发起聊天」，选择要联系的设备。')
  await click('发起聊天')
  expect(sidebar()).toBeDefined()
  expect(text(root)).toContain('选择目标设备')
  expect(text(root)).not.toContain('删除会话')
  const checkbox = find(node => node.tag === 'input' && node.props.type === 'checkbox')!
  checkbox.checked = true
  checkbox.dispatchEvent(new Event('change'))
  await nextTick()
  expect(find(node => node.tag === 'button' && text(node) === '打开会话')?.props.disabled).toBe(false)
  api.openRoom.mockResolvedValueOnce({ id: 'new' })
  api.inbox.mockResolvedValue(roomList('new'))
  const form = find(node => node.tag === 'form')!
  ;(form.props.onSubmit as (event: Event) => void)(new Event('submit'))
  await vi.advanceTimersByTimeAsync(0)
  expect(api.openRoom).toHaveBeenCalledWith(['desktop'])
  expect(chat()).toBe('new')
  expect(text(sidebar()!)).toContain('new')
})

test('explains what to check when the chat device list is unavailable or empty', async () => {
  const unavailableDirectory: ChatDirectory = { me: 'local', ready: false, devices: [] }
  api.inbox.mockResolvedValue(roomList())
  api.directory.mockResolvedValue(unavailableDirectory)
  await resize(true)
  await click('设备消息')
  expect(text(sidebar()!)).toContain('点击「发起聊天」，选择要联系的设备。')
  await click('发起聊天')
  expect(text(root)).toContain('请在「设备互联」确认本机已连接授权服务器')
  expect(text(root)).toContain('请让设备中心管理员确认是否已开通设备消息')

  api.directory.mockResolvedValue({ ...unavailableDirectory, ready: true })
  await vi.advanceTimersByTimeAsync(2000)
  expect(text(root)).toContain('暂无其他可聊天的设备')
  expect(text(root)).toContain('对方已获准接入同一设备中心')
  expect(text(root)).not.toContain('暂时无法选择设备')
})

test('deletes the right-clicked conversation while keeping a different conversation open', async () => {
  await click('设备消息')
  expect(text(root)).not.toContain('会话设置')
  rowEvent('older', 'onContextmenu', 'contextmenu', { clientX: 120, clientY: 85 })
  await nextTick()
  expect(chat()).toBe('recent')
  await click('删除会话')
  expect(text(root)).toContain('确定删除「older」')
  expect(text(root)).toContain('此操作不可撤销')
  await click('取消删除')
  expect(api.deleteRoom).not.toHaveBeenCalled()
  await click('删除会话')
  api.deleteRoom.mockRejectedValueOnce(new Error('offline'))
  await click('确认删除')
  expect(text(root)).toContain('删除会话失败：offline')
  expect(chat()).toBe('recent')

  // Let a poll started before deletion return an outdated list after deletion.
  let resolvePoll!: (value: ChatInbox) => void
  api.inbox.mockImplementationOnce(() => new Promise<ChatInbox>(resolve => { resolvePoll = resolve }))
  await vi.advanceTimersByTimeAsync(4000)
  api.inbox.mockResolvedValue(roomList('recent'))
  api.deleteRoom.mockResolvedValueOnce({ id: 'older' })
  await click('确认删除')
  expect(api.deleteRoom).toHaveBeenLastCalledWith('older')
  expect(chat()).toBe('recent')
  resolvePoll(roomList('recent', 'older'))
  await nextTick()
  await nextTick()
  expect(text(sidebar()!)).toContain('recent')
  expect(text(sidebar()!)).not.toContain('older')
})

test('opens the deletion menu on touch hold without treating a scroll or release as a tap', async () => {
  await resize(true)
  await click('设备消息')
  const touch = { pointerId: 1, pointerType: 'touch', isPrimary: true, clientX: 90, clientY: 80 }
  rowEvent('older', 'onPointerdown', 'pointerdown', touch)
  rowEvent('older', 'onPointermove', 'pointermove', { ...touch, clientY: 110 })
  await vi.advanceTimersByTimeAsync(650)
  expect(text(root)).not.toContain('删除会话')

  rowEvent('older', 'onPointerdown', 'pointerdown', touch)
  await vi.advanceTimersByTimeAsync(500)
  expect(text(root)).toContain('删除会话')
  rowEvent('older', 'onPointerup', 'pointerup', touch)
  rowEvent('older', 'onClick', 'click', { detail: 1 })
  expect(chat()).toBeUndefined()
  await click('删除会话')
  api.inbox.mockResolvedValue(roomList('recent'))
  api.deleteRoom.mockResolvedValueOnce({ id: 'older' })
  await click('确认删除')
  expect(api.deleteRoom).toHaveBeenCalledWith('older')
  expect(text(sidebar()!)).not.toContain('older')
})

test('offers group management on the owner’s group row', async () => {
  const inbox = roomList('recent', 'group')
  Object.assign(inbox.rooms[1]!.room, { owner_key: 'local', can_manage: true })
  api.inbox.mockResolvedValue(inbox)
  await click('设备消息')
  rowEvent('group', 'onContextmenu', 'contextmenu', { clientX: 120, clientY: 85 })
  await nextTick()
  await click('管理群聊')
  expect(chat()).toBe('group')
  expect(find(node => node.props['data-room'] === 'group')?.props['data-managing-group']).toBe(true)
  expect(api.deleteRoom).not.toHaveBeenCalled()
})

test('shows updated avatars from the directory with no avatar editor in the inbox', async () => {
  const oldDirectory: ChatDirectory = { me: 'local', ready: true, devices: [], avatars: { local: 'cat' } }
  api.directory.mockResolvedValue(oldDirectory)
  await click('设备消息')
  const avatar = () => find(node => node.props['data-room'] !== undefined)?.props['data-avatar']
  expect(avatar()).toBe('cat')
  expect(text(root)).not.toContain('头像设置')
  api.directory.mockResolvedValue({ ...oldDirectory, avatars: { local: 'wave' } })
  await vi.advanceTimersByTimeAsync(4000)
  expect(avatar()).toBe('wave')
})

// @vitest-environment happy-dom
import { renderToString } from 'vue/server-renderer'
import { createApp, h, nextTick, shallowRef } from 'vue'
import { afterEach, expect, test, vi } from 'vitest'
import DeviceChatMessage from '../src/components/device-chat/DeviceChatMessage.vue'
import { refreshOlderMessages, type LocalMessage } from '../src/components/device-chat/deviceChatHistory'
import type { ChatDirectory, ChatHistory, ChatMessage } from '../src/deviceChatApi'
import { t } from '../src/i18n'

const directory: ChatDirectory = { me: 'local', ready: true, devices: [{ peer_id: 'peer', name: '其他设备', online: true }] }
const message: ChatMessage = {
  seq: 1, id: 'message', sender: 'local', text: 'secret text', received: 1700000000000,
  deliveries: [{ target: 'peer', state: 'delivered', error: null }], attachments: [],
}
const room = { id: 'room', members: ['local', 'peer'], revision: 1, owner_key: '', name: '', can_manage: false }
const render = async (value: ChatMessage | LocalMessage, recalling = false) => (await renderToString(h(DeviceChatMessage, {
  message: value, directory, roomId: room.id, cancelling: false, recalling,
}))).replace(/<!--[\s\S]*?-->/g, '')

const actions = vi.hoisted(() => ({ translate: vi.fn(), copy: vi.fn(), copyImage: vi.fn() }))
vi.mock('../src/deviceChatApi', async importOriginal => ({
  ...await importOriginal<typeof import('../src/deviceChatApi')>(),
  deviceChatApi: () => ({
    translate: actions.translate,
    downloadUrl: () => '/test-attachment',
    previewUrl: (room: string, seq: number, position: number) => `/${room}/${seq}/${position}?preview=true`,
  }),
}))
vi.mock('../src/clipboard', () => ({ copyText: actions.copy }))
vi.mock('../src/imagePreviewActions', () => ({ copyPreviewImage: actions.copyImage }))

let unmount: (() => void) | undefined
afterEach(() => { unmount?.(); unmount = undefined; vi.resetAllMocks() })

function mountMessage(value: ChatMessage | LocalMessage, recalling = false) {
  const current = shallowRef(value)
  const onRecall = vi.fn()
  const dialog = document.createElement('aside')
  dialog.setAttribute('role', 'dialog')
  const container = document.createElement('div')
  dialog.appendChild(container)
  document.body.appendChild(dialog)
  const app = createApp({ render: () => h(DeviceChatMessage, {
    message: current.value, directory, roomId: room.id, cancelling: false, recalling, onRecall,
  }) })
  app.mount(container)
  unmount = () => { app.unmount(); dialog.remove() }
  return { current, onRecall, container, dialog, bubble: container.querySelector('.device-chat-bubble')! }
}

const buttons = () => Array.from(document.querySelectorAll<HTMLButtonElement>('.message-menu button'))

async function openMenu(target: Element) {
  target.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 60, clientY: 40 }))
  await nextTick()
}

async function click(label: string) {
  const button = buttons().find(button => button.textContent?.trim() === label)
  expect(button, label).toBeDefined()
  button!.click()
  await Promise.resolve()
  await nextTick()
}

test('opens the outgoing menu from the message text and recalls through the existing event', async () => {
  const { container, dialog, onRecall } = mountMessage(message)
  expect(container.textContent).not.toContain('撤回')
  await openMenu(container.querySelector('.device-chat-text')!)
  expect(dialog.querySelector('.message-menu')).not.toBeNull()
  expect(buttons().map(button => button.textContent?.trim())).toEqual(['复制', '翻译', '撤回'])
  expect(buttons()[2]?.querySelector('svg')).toBeNull()
  await click('撤回')
  expect(onRecall).toHaveBeenCalledExactlyOnceWith(message.id)
  expect(buttons()).toHaveLength(0)
})

test.each([
  { ...message, sender: 'peer' },
  { ...message, seq: null, state: 'sending' } satisfies LocalMessage,
])('offers copy and translation without recall for an incoming or local draft message', async value => {
  const { bubble } = mountMessage(value)
  await openMenu(bubble)
  expect(buttons().map(button => button.textContent?.trim())).toEqual(['复制', '翻译'])
})

test('keeps attachment-only recall available and disables it during a request', async () => {
  const { bubble } = mountMessage({ ...message, text: null,
    attachments: [{ position: 0, name: 'photo.jpg', size: 3, preview_type: null }],
  }, true)
  await openMenu(bubble)
  expect(buttons()).toHaveLength(1)
  expect(buttons()[0]?.textContent?.trim()).toBe('撤回中…')
  expect(buttons()[0]?.disabled).toBe(true)
})

test.each(['local', 'peer'])('copies an image-only message from %s, with recall restricted to the sender', async sender => {
  actions.copyImage.mockResolvedValue(undefined)
  const { bubble, container } = mountMessage({ ...message, sender, text: null,
    attachments: [{ position: 0, name: 'photo.png', size: 3, preview_type: 'image/png' }],
  })
  await openMenu(bubble.querySelector('img')!)
  expect(buttons().map(button => button.textContent?.trim())).toEqual(
    sender === 'local' ? [t('image.copy'), '撤回'] : [t('image.copy')],
  )
  await click(t('image.copy'))
  expect(actions.copyImage).toHaveBeenCalledExactlyOnceWith('/room/1/0?preview=true', expect.any(AbortSignal))
  expect(container.querySelector('[role="status"]')?.textContent).toBe(t('image.copied'))
})

test('copies the thumbnail selected in a message with multiple images', async () => {
  actions.copyImage.mockResolvedValue(undefined)
  const { bubble } = mountMessage({ ...message, attachments: [
    { position: 0, name: 'first.png', size: 3, preview_type: 'image/png' },
    { position: 1, name: 'second.png', size: 3, preview_type: 'image/png' },
  ] })
  await openMenu(bubble.querySelector('img[alt="second.png"]')!)
  await click(t('image.copy'))
  expect(actions.copyImage).toHaveBeenCalledExactlyOnceWith('/room/1/1?preview=true', expect.any(AbortSignal))
})

test('opens the message menu on touch hold and dismisses it on Escape', async () => {
  vi.useFakeTimers()
  try {
    const { bubble } = mountMessage(message)
    bubble.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, pointerType: 'touch', isPrimary: true, pointerId: 1 }))
    await vi.advanceTimersByTimeAsync(500)
    expect(buttons().map(button => button.textContent?.trim())).toEqual(['复制', '翻译', '撤回'])
    buttons()[0]!.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, cancelable: true, key: 'Escape' }))
    await nextTick()
    expect(buttons()).toHaveLength(0)
  } finally {
    vi.useRealTimers()
  }
})

test('copies the original and renders translation until the message is recalled', async () => {
  actions.copy.mockResolvedValue(undefined)
  actions.translate.mockResolvedValue({ translation: '译文' })
  const { bubble, container, current } = mountMessage(message)
  await openMenu(bubble)
  await click('复制')
  expect(actions.copy).toHaveBeenCalledExactlyOnceWith('secret text')
  expect(container.textContent).toContain('已复制')
  await openMenu(bubble)
  await click('翻译')
  expect(actions.translate).not.toHaveBeenCalled()
  await click('翻译成中文')
  expect(actions.translate).toHaveBeenCalledExactlyOnceWith('secret text', 'zh', expect.any(AbortSignal))
  expect(container.querySelector('.device-chat-translation')?.textContent).toContain('译文')
  current.value = { ...message, recalled: true, text: null }
  await nextTick()
  expect(container.querySelector('.device-chat-translation')).toBeNull()
})

test('recalled messages hide content, attachments and receipts and show pending sync', async () => {
  const recalled = { ...message, recalled: true, recall_pending: 2,
    attachments: [{ position: 0, name: 'secret.txt', size: 3, preview_type: null }] }
  const html = await render(recalled)
  expect(html).toContain('你撤回了一条消息')
  expect(html).toContain('等待 2 台设备同步')
  expect(html).not.toContain('secret')
  expect(html).not.toContain('已送达')
  expect(html).not.toContain('撤回</button>')
  expect(await render({ ...recalled, sender: 'peer', recall_pending: 0 })).toContain('其他设备 撤回了一条消息')
})

test('recall version refresh reloads all previously loaded history pages', async () => {
  const page = (seqs: number[], next: number | null): ChatHistory => ({
    room, recall_version: 2, next_before: next,
    messages: seqs.map(seq => ({ ...message, seq, id: String(seq), recalled: seq === 1 })),
  })
  const history = vi.fn().mockResolvedValueOnce(page([3, 4], 3)).mockResolvedValueOnce(page([1, 2], null))
  const result = await refreshOlderMessages({ history }, room.id, page([5, 6], 5), 1)
  expect(history.mock.calls).toEqual([['room', 5], ['room', 3]])
  expect(result.messages.map(item => item.seq)).toEqual([1, 2, 3, 4])
  expect(result.messages[0]?.recalled).toBe(true)
  expect(result.next_before).toBeNull()
})

test('history refresh rejects mixed versions so polling can retry consistently', async () => {
  const current: ChatHistory = { room, recall_version: 2, next_before: 5, messages: [] }
  const history = vi.fn().mockResolvedValue({ ...current, recall_version: 3, next_before: null })
  await expect(refreshOlderMessages({ history }, room.id, current, 1)).rejects.toThrow('自动重试')
})

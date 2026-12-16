// @vitest-environment happy-dom
import { createApp, nextTick, type App } from 'vue'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import DeviceChatInbox from '../src/components/device-chat/DeviceChatInbox.vue'
import type { ChatDirectory, ChatHistory, ChatInbox, ChatMessage, ChatRoom } from '../src/deviceChatApi'

const api = vi.hoisted(() => ({ inbox: vi.fn(), unread: vi.fn(), directory: vi.fn(), history: vi.fn(), send: vi.fn() }))
vi.mock('../src/deviceChatApi', async importOriginal => ({
  ...await importOriginal<typeof import('../src/deviceChatApi')>(),
  deviceChatApi: () => api,
}))

const room = (id: string): ChatRoom => ({ id, name: id, members: ['local', 'peer'], revision: 1, owner_key: '', can_manage: false })
let app: App

beforeEach(() => {
  vi.resetAllMocks()
  localStorage.clear()
  document.body.innerHTML = '<main id="app"></main>'
  api.unread.mockResolvedValue({ unread: 0 })
  api.directory.mockResolvedValue({ me: 'local', ready: true, devices: [] } satisfies ChatDirectory)
  api.inbox.mockResolvedValue({ unread: 0, next_before: null, rooms: ['工作群', '另一个群'].map(id => ({
    room: room(id), unread: 0, latest: null,
  })) } satisfies ChatInbox)
  api.history.mockImplementation(async (id: string): Promise<ChatHistory> => ({ room: room(id), messages: [], next_before: null }))
  app = createApp(DeviceChatInbox)
  app.mount('#app')
})

afterEach(() => { app.unmount(); vi.restoreAllMocks(); document.body.innerHTML = ''; localStorage.clear() })

const composer = () => document.querySelector<HTMLTextAreaElement>('textarea[aria-label="设备消息"]')!

async function openInbox() {
  document.querySelector<HTMLButtonElement>('button[aria-label="设备消息"]')!.click()
  await vi.waitFor(() => expect(composer()).not.toBeNull())
}

async function closeInbox() {
  document.querySelector<HTMLButtonElement>('button[aria-label="关闭设备消息"]')!.click()
  await nextTick()
  expect(composer()).toBeNull()
}

function typeText(value: string) {
  composer().value = value
  composer().dispatchEvent(new Event('input', { bubbles: true }))
}

test('restores unsent text after closing the inbox and keeps drafts separate between rooms', async () => {
  await openInbox()
  const draft = '还没有发送，\n保留这段文字。  '
  typeText(draft)
  await closeInbox()
  await openInbox()
  expect(composer().value).toBe(draft)

  document.querySelector<HTMLButtonElement>('.device-chat-room-row[title="另一个群"]')!.click()
  await vi.waitFor(() => expect(composer()?.value).toBe(''))
  typeText('第二个会话的草稿')
  document.querySelector<HTMLButtonElement>('.device-chat-room-row[title="工作群"]')!.click()
  await vi.waitFor(() => expect(composer()?.value).toBe(draft))
  expect(api.send).not.toHaveBeenCalled()
})

test('keeps text after a failed send and clears it after a successful send', async () => {
  const draft = '发送失败后仍要保留'
  api.send.mockRejectedValueOnce(new Error('暂时离线')).mockResolvedValue({ id: 'sent' })
  await openInbox()
  typeText(draft)
  composer().form!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await vi.waitFor(() => expect(document.querySelector('[role="alert"]')?.textContent).toContain('暂时离线'))
  await closeInbox()
  await openInbox()
  expect(composer().value).toBe(draft)

  composer().form!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await vi.waitFor(() => expect(composer().value).toBe(''))
  await closeInbox()
  await openInbox()
  expect(composer().value).toBe('')
})

test('a send confirmation preserves a different draft written by another window', async () => {
  let confirmSend!: (result: { id: string }) => void
  api.send.mockImplementation(() => new Promise(resolve => { confirmSend = resolve }))
  await openInbox()
  typeText('正在发送的文字')
  composer().form!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await vi.waitFor(() => expect(api.send).toHaveBeenCalledOnce())

  localStorage.setItem(localStorage.key(0)!, '另一个窗口里后来写的草稿')
  confirmSend({ id: 'sent' })
  await vi.waitFor(() => expect(composer().value).toBe(''))
  await closeInbox()
  await openInbox()
  expect(composer().value).toBe('另一个窗口里后来写的草稿')
})

test.each(['desktop', 'mobile'] as const)('quotes an incoming message, restores the selection, and sends the reference on %s', async layout => {
  const reference = { id: 'a'.repeat(32), sender: 'b'.repeat(64) }
  const original: ChatMessage = { ...reference, seq: 1, text: '对方的原话', received: 1000, deliveries: [], attachments: [] }
  const messages: ChatMessage[] = [original]
  api.directory.mockResolvedValue({ me: 'local', ready: true, devices: [{ peer_id: reference.sender, name: '对方设备', online: true }] })
  api.history.mockImplementation(async (id: string) => ({ room: room(id), messages: [...messages], next_before: null }))
  api.send.mockImplementation(async (_room, _revision, draft) => {
    messages.push({ ...draft, seq: 2, sender: 'local', received: 2000, deliveries: [],
      quote: { state: 'available', text: original.text, attachments: 0 } })
    return { id: draft.id }
  })
  if (layout === 'mobile') {
    app.unmount()
    const matchMedia = window.matchMedia.bind(window)
    vi.spyOn(window, 'matchMedia').mockImplementation(query => query === '(max-width: 760px)'
      ? Object.assign(new EventTarget(), { matches: true, media: query }) as MediaQueryList
      : matchMedia(query))
    app = createApp(DeviceChatInbox, { iconOnly: true })
    app.mount('#app')
  }

  async function openConversation() {
    if (layout === 'desktop') return openInbox()
    document.querySelector<HTMLButtonElement>('button[aria-label="设备消息"]')!.click()
    const roomSelector = '.device-chat-room-row[title="工作群"]'
    await vi.waitFor(() => expect(document.querySelector(roomSelector)).not.toBeNull())
    document.querySelector<HTMLButtonElement>(roomSelector)!.click()
    await vi.waitFor(() => expect(composer()).not.toBeNull())
    expect(composer().closest('.device-chat-conversation')?.classList.contains('is-compact')).toBe(true)
  }

  async function chooseQuote() {
    const bubble = document.querySelector('.device-chat-bubble')!
    if (layout === 'mobile') {
      vi.useFakeTimers()
      try {
        const touch = { bubbles: true, pointerType: 'touch', isPrimary: true, pointerId: 1 }
        bubble.dispatchEvent(new PointerEvent('pointerdown', touch))
        await vi.advanceTimersByTimeAsync(500)
        bubble.dispatchEvent(new PointerEvent('pointerup', touch))
      } finally { vi.useRealTimers() }
    } else {
      bubble.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }))
    }
    await nextTick()
    Array.from(document.querySelectorAll<HTMLButtonElement>('.message-menu button'))
      .find(button => button.textContent?.trim() === '引用')!.click()
    await nextTick()
  }

  await openConversation()
  typeText('我的回复')
  await chooseQuote()
  document.querySelector<HTMLButtonElement>('.device-chat-reply-draft button')!.click()
  await nextTick()
  expect(document.querySelector('.device-chat-reply-draft')).toBeNull()
  expect(composer().value).toBe('我的回复')
  expect(document.querySelector('.device-chat-message-meta')?.textContent).not.toContain('引用')
  await chooseQuote()
  expect(document.querySelector('.device-chat-reply-draft')?.textContent).toContain('对方的原话')
  await closeInbox()
  await openConversation()
  expect(composer().value).toBe('我的回复')
  expect(document.querySelector('.device-chat-reply-draft')?.textContent).toContain('对方设备')

  composer().form!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await vi.waitFor(() => expect(document.querySelector('.device-chat-message .device-chat-quote')?.textContent).toContain('对方的原话'))
  expect(api.send).toHaveBeenCalledWith('工作群', 1, expect.objectContaining({ text: '我的回复', reply_to: reference }), expect.any(AbortSignal))
  expect(document.querySelector('.device-chat-reply-draft')).toBeNull()
  await closeInbox()
  await openConversation()
  expect(document.querySelector('.device-chat-reply-draft')).toBeNull()
})

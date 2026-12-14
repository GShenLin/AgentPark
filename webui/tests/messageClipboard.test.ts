// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, ref } from 'vue'
import type { MessageEnvelope } from '../src/api'
import { memoryClipboardMessage } from '../src/components/memoryMessageText'
import { composeMessage, type MessageAttachment } from '../src/composables/messageAttachments'
import { useMessageAttachments } from '../src/composables/useMessageAttachments'
import { MESSAGE_CLIPBOARD_TYPE, writeClipboardMessage } from '../src/messageClipboard'
import { uploadFiles } from '../src/uploadApi'

vi.mock('../src/uploadApi', () => ({ uploadFiles: vi.fn() }))
const parts: MessageEnvelope['parts'] = [
  { type: 'resource', resource: { uri: '/uploads/a.png', kind: 'image', mime: 'image/png' } },
  { type: 'resource', resource: { uri: '/uploads/b.pdf', name: 'Report', kind: 'doc' } },
]
function event(type: string, data: DataTransfer) {
  return Object.defineProperty(new Event(type, { bubbles: true, cancelable: true }), 'clipboardData', { value: data }) as ClipboardEvent
}
const cleanup: Array<() => void> = []
afterEach(() => { while (cleanup.length) cleanup.pop()!(); vi.clearAllMocks() })
async function copy(message: MessageEnvelope) {
  const data = new DataTransfer()
  const previous = Object.getOwnPropertyDescriptor(document, 'execCommand')
  Object.defineProperty(document, 'execCommand', { configurable: true, value: (command: string) => {
    expect(command).toBe('copy')
    return !document.dispatchEvent(event('copy', data))
  } })
  cleanup.push(() => { if (previous) Object.defineProperty(document, 'execCommand', previous); else Reflect.deleteProperty(document, 'execCommand') })
  await writeClipboardMessage(memoryClipboardMessage(message))
  return data
}
function composer() {
  const text = ref('left-OLD-right'), attachments = ref<MessageAttachment[]>([]), onError = vi.fn()
  const host = document.createElement('div')
  const app = createApp({ setup() {
    const { paste } = useMessageAttachments({ text, attachments, context: () => 'test', onError })
    return () => h('textarea', { value: text.value, onPaste: paste,
      onInput: (e: Event) => { text.value = (e.target as HTMLTextAreaElement).value } })
  } })
  app.mount(host)
  cleanup.push(() => app.unmount())
  const input = host.querySelector('textarea')!
  input.setSelectionRange(5, 8)
  return { input, text, attachments, onError, paste: (data: DataTransfer) => {
    expect(input.dispatchEvent(event('paste', data))).toBe(false)
  } }
}
describe('history message clipboard', () => {
  it('replaces selected text and composes the original image and document in order without uploading', async () => {
    const data = await copy({ role: 'user', parts: [{ type: 'text', text: 'caption' }, ...parts] })
    expect(data.getData('text/plain')).toBe('caption')
    const draft = composer()
    draft.paste(data)
    expect(draft.text.value).toBe('left-caption-right')
    expect(composeMessage(draft.text.value, draft.attachments.value, 'chat')).toEqual({ role: 'user', parts: [
      { type: 'text', text: 'left-caption-right' },
      { type: 'resource', resource: { uri: '/uploads/a.png', name: 'a.png', kind: 'image', mime: 'image/png', source: 'chat' } },
      { type: 'resource', resource: { uri: '/uploads/b.pdf', name: 'Report', kind: 'doc', mime: '', source: 'chat' } },
    ] })
    expect(uploadFiles).not.toHaveBeenCalled()
    expect(draft.onError).not.toHaveBeenCalled()
  })
  it('pastes attachment-only messages without deleting selected text or duplicating files', async () => {
    const data = await copy({ role: 'user', parts }), draft = composer()
    draft.paste(data); draft.paste(data)
    expect(draft.text.value).toBe('left-OLD-right')
    expect([draft.input.selectionStart, draft.input.selectionEnd]).toEqual([5, 8])
    expect(draft.attachments.value.map(file => file.name)).toEqual(['a.png', 'Report'])
  })
  it.each([{ scope: 'other-device' }, { attachments: [{ name: 'missing-path' }] }])('rejects invalid references atomically: %o', async change => {
    const data = await copy({ role: 'user', parts }), draft = composer()
    data.setData(MESSAGE_CLIPBOARD_TYPE, JSON.stringify({ ...JSON.parse(data.getData(MESSAGE_CLIPBOARD_TYPE)), ...change }))
    draft.paste(data)
    expect(draft.onError).toHaveBeenCalledOnce()
    expect(draft.attachments.value).toEqual([])
    expect(draft.text.value).toBe('left-OLD-right')
  })
})

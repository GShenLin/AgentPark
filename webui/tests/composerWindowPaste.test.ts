import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createRenderer, ref } from 'vue'
import { useComposerWindowPaste } from '../src/composables/useComposerWindowPaste'
import { useMessageAttachments } from '../src/composables/useMessageAttachments'
import type { MessageAttachment } from '../src/composables/messageAttachments'
import { createBoardClipboardHandlers } from '../src/components/agent-board/boardClipboardHandlers'
import { BOARD_NODES_CLIPBOARD_TEXT_PREFIX } from '../src/components/agent-board/boardClipboardProtocol'

const upload = vi.hoisted(() => vi.fn())
vi.mock('../src/uploadApi', () => ({ uploadFiles: upload }))
const boardUpload = vi.hoisted(() => vi.fn())
vi.mock('../src/composables/droppedPaths', () => ({ resolveDroppedPaths: vi.fn(), uploadPastedImageFiles: boardUpload }))

class ElementStub { constructor(readonly editable = false) {} closest() { return this.editable ? this : null } }
class TextareaStub extends ElementStub {}
const renderer = createRenderer<object, object>({
  patchProp() {}, insert() {}, remove() {}, createElement: () => ({}),
  createText: () => ({}), createComment: () => ({}), setText() {}, setElementText() {},
  parentNode: () => null, nextSibling: () => null,
})
const cleanups: Array<() => void> = []
beforeEach(() => {
  vi.stubGlobal('window', new EventTarget())
  vi.stubGlobal('document', { querySelector: vi.fn(() => null) })
  vi.stubGlobal('Element', ElementStub)
  vi.stubGlobal('HTMLTextAreaElement', TextareaStub)
  upload.mockReset().mockImplementation(async (files: File[]) => ({
    files: files.map(file => ({ name: file.name, path: `/uploads/${file.name}`, kind: file.type.startsWith('image/') ? 'image' : 'file' })),
  }))
  boardUpload.mockReset()
})
afterEach(() => { cleanups.splice(0).forEach(fn => fn()); vi.unstubAllGlobals() })

function setup() {
  const text = ref('existing draft\n'), attachments = ref<MessageAttachment[]>([]), active = ref(true), error = vi.fn()
  const app = renderer.createApp({ setup() {
    const shared = useMessageAttachments({ text, attachments, context: () => 'graph:node', onError: error })
    useComposerWindowPaste({ text, active: () => active.value, paste: shared.paste })
    return () => null
  } })
  app.mount({})
  cleanups.push(() => app.unmount())
  return { text, attachments, active, error, app }
}
function paste(files: File[] = [], text = '', target: unknown = null, prevented = false) {
  const event = new Event('paste', { cancelable: true }) as ClipboardEvent
  Object.defineProperty(event, 'clipboardData', { value: {
    types: files.length ? ['Files', 'text/plain'] : ['text/plain'], files,
    items: files.map(file => ({ kind: 'file', getAsFile: () => file })),
    getData: (type: string) => type === 'text/plain' ? text : '',
  } })
  if (target) Object.defineProperty(event, 'target', { value: target })
  if (prevented) event.preventDefault()
  window.dispatchEvent(event)
  return event
}
const flushUpload = async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve() }

test.each([['image.png', 'image/png'], ['notes.pdf', 'application/pdf']])('unfocused paste adds %s to the unsent attachments', async (name, mime) => {
  const h = setup(), file = new File(['data'], name, { type: mime })
  const event = paste([file])
  expect(event.defaultPrevented).toBe(true)
  await flushUpload()
  expect(upload).toHaveBeenCalledExactlyOnceWith([file], 'message-composer')
  expect(h.attachments.value).toMatchObject([{ name, path: `/uploads/${name}` }])
  expect(h.text.value).toBe('existing draft\n')
})
test('mixed text and files inserts text once and retains the existing draft', async () => {
  const h = setup()
  paste([new File(['png'], 'shot.png', { type: 'image/png' })], 'caption')
  await flushUpload()
  expect(h.text.value).toBe('existing draft\ncaption')
  expect(h.attachments.value).toHaveLength(1)
})
test('plain text is appended to the unsent draft without any upload', () => {
  const h = setup()
  expect(paste([], 'pasted\ntext').defaultPrevented).toBe(true)
  expect(h.text.value).toBe('existing draft\npasted\ntext')
  expect(upload).not.toHaveBeenCalled()
})
test('focused editors and already-handled paste are left to their existing handlers', () => {
  const h = setup(), file = new File(['x'], 'shot.png')
  paste([file], 'text', new ElementStub(true))
  paste([file], 'text', null, true)
  expect(upload).not.toHaveBeenCalled()
  expect(h.text.value).toBe('existing draft\n')
})
test('collapsed chat, settings and modal dialogs do not receive draft paste', () => {
  const h = setup()
  h.active.value = false
  paste([new File(['x'], 'shot.png')], 'hidden')
  h.active.value = true
  vi.mocked(document.querySelector).mockReturnValue({} as Element)
  paste([new File(['x'], 'shot.png')], 'modal')
  expect(upload).not.toHaveBeenCalled()
  expect(h.text.value).toBe('existing draft\n')
})
test('upload failure reports an error and leaves the draft intact', async () => {
  const h = setup()
  upload.mockRejectedValueOnce(new Error('Upload failed'))
  paste([new File(['x'], 'shot.png')])
  await flushUpload()
  expect(h.error).toHaveBeenCalledWith('Upload failed')
  expect(h.attachments.value).toEqual([])
  expect(h.text.value).toBe('existing draft\n')
})
test('unmount removes the window paste listener', () => {
  setup().app.unmount()
  paste([new File(['x'], 'shot.png')])
  expect(upload).not.toHaveBeenCalled()
})

// Both real window handlers are registered; ownership must not depend on which
// component mounted first or whether the conversation can currently compose.
function workspace(boardFirst: boolean) {
  const conversationOpen = ref(true), view = ref('board')
  const pasteContent = vi.fn(async () => {}), pasteSnapshot = vi.fn(async () => {})
  const board = createBoardClipboardHandlers({
    active: () => view.value === 'board' && !conversationOpen.value,
    makeSnapshot: () => null, onCopied: vi.fn(),
    placement: () => ({ kind: 'selection-anchor' }),
    pasteContent, pasteSnapshot, setError: vi.fn(),
  })
  if (boardFirst) window.addEventListener('paste', board.onPaste)
  const composer = setup()
  if (!boardFirst) window.addEventListener('paste', board.onPaste)
  cleanups.push(() => window.removeEventListener('paste', board.onPaste))
  return { ...composer, conversationOpen, view, pasteContent, pasteSnapshot }
}

test.each([true, false])('conversation blank-area paste never creates an Agent (board listener first: %s)', async boardFirst => {
  const h = workspace(boardFirst)
  // The message body and the blank area below the session list are non-editors.
  paste([], 'message body', new ElementStub())
  paste([], '\nsession list', new ElementStub())
  const file = new File(['png'], 'shot.png', { type: 'image/png' })
  paste([file], '\ncaption', new ElementStub())
  await flushUpload()
  expect(h.text.value).toBe('existing draft\nmessage body\nsession list\ncaption')
  expect(h.attachments.value).toHaveLength(1)
  expect(upload).toHaveBeenCalledExactlyOnceWith([file], 'message-composer')
  expect(boardUpload).not.toHaveBeenCalled()
  expect(h.pasteContent).not.toHaveBeenCalled()
  expect(h.pasteSnapshot).not.toHaveBeenCalled()
})

test('closing the conversation restores Board paste, reopening restores draft paste', () => {
  const h = workspace(true)
  h.conversationOpen.value = false
  h.active.value = false
  paste([], 'Board only')
  expect(h.pasteContent).toHaveBeenCalledExactlyOnceWith('Board only', [], { kind: 'selection-anchor' })
  expect(h.text.value).toBe('existing draft\n')
  h.conversationOpen.value = true
  h.active.value = true
  paste([], 'draft only')
  expect(h.text.value).toBe('existing draft\ndraft only')
  expect(h.pasteContent).toHaveBeenCalledTimes(1)
})

test('read-only or loading conversations cannot fall back to PasteAgent', () => {
  const h = workspace(true)
  h.active.value = false
  paste([], 'read only')
  paste([new File(['png'], 'shot.png', { type: 'image/png' })])
  expect(h.pasteContent).not.toHaveBeenCalled()
  expect(boardUpload).not.toHaveBeenCalled()
  expect(upload).not.toHaveBeenCalled()
  expect(h.text.value).toBe('existing draft\n')
})

test('settings and modal dialogs never trigger Board paste', () => {
  const h = workspace(true)
  h.active.value = false
  h.conversationOpen.value = false
  h.view.value = 'settings'
  expect(paste([], 'settings').defaultPrevented).toBe(false)
  h.view.value = 'board'
  vi.mocked(document.querySelector).mockReturnValue({} as Element)
  expect(paste([], 'modal').defaultPrevented).toBe(false)
  expect(h.pasteContent).not.toHaveBeenCalled()
})

test('copied node markers in conversations are rejected, not pasted as new nodes', () => {
  const h = workspace(true)
  expect(paste([], `${BOARD_NODES_CLIPBOARD_TEXT_PREFIX}{}`).defaultPrevented).toBe(true)
  expect(h.error).toHaveBeenCalledWith('请将复制的智能体粘贴到看板画布。')
  expect(h.pasteSnapshot).not.toHaveBeenCalled()
  expect(h.pasteContent).not.toHaveBeenCalled()
  expect(h.text.value).toBe('existing draft\n')
})

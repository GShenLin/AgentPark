import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createBoardClipboardHandlers } from '../src/components/agent-board/boardClipboardHandlers'
import type { BoardClipboardSnapshot } from '../src/components/agent-board/boardClipboard'
import { BOARD_NODES_CLIPBOARD_TEXT_PREFIX } from '../src/components/agent-board/boardClipboardProtocol'

const upload = vi.hoisted(() => vi.fn())
vi.mock('../src/composables/droppedPaths', () => ({ uploadPastedImageFiles: upload }))
class ElementStub { constructor(readonly editable = false) {} closest() { return this.editable ? this : null } }
beforeEach(() => {
  vi.stubGlobal('window', { getSelection: vi.fn(() => null) })
  vi.stubGlobal('document', { querySelector: vi.fn(() => null) })
  vi.stubGlobal('Element', ElementStub)
  upload.mockReset().mockResolvedValue([{ path: '/shot.png', kind: 'image' }])
})
afterEach(() => vi.unstubAllGlobals())

function clipboard(text = '', files: File[] = []) {
  const formats = new Map([['text/plain', text]])
  return {
    get types() { return [...formats.keys()] },
    items: files.map(file => ({ kind: 'file', type: file.type, getAsFile: () => file })),
    getData: (format: string) => formats.get(format) || '',
    setData: (format: string, value: string) => formats.set(format, value),
    clearData: () => formats.clear(),
  } as unknown as DataTransfer
}
function event(data: DataTransfer, target?: ElementStub) {
  const result = new Event('paste', { cancelable: true }) as ClipboardEvent
  Object.defineProperty(result, 'clipboardData', { value: data })
  if (target) Object.defineProperty(result, 'target', { value: target })
  return result
}
function setup() {
  const snapshot = { graphId: 'g', nodes: [{ id: 'a' }], links: [] } as BoardClipboardSnapshot
  const options = {
    active: vi.fn(() => true), makeSnapshot: vi.fn(() => snapshot), onCopied: vi.fn(),
    placement: vi.fn(() => ({ kind: 'selection-anchor' as const })),
    pasteSnapshot: vi.fn(async () => {}), pasteContent: vi.fn(async () => {}), setError: vi.fn(),
  }
  return { ...createBoardClipboardHandlers(options), ...options, snapshot }
}
const flush = async () => { await Promise.resolve(); await Promise.resolve(); await Promise.resolve() }

test('Board node copy/paste retains the marker protocol and resets placement count', () => {
  const h = setup(), data = clipboard('old text'), copy = event(data)
  h.onCopy(copy)
  expect(copy.defaultPrevented).toBe(true)
  expect(h.onCopied).toHaveBeenCalledOnce()
  expect(data.getData('text/plain')).toMatch(/^AgentParkClipboard:/)
  h.onPaste(event(data))
  expect(h.pasteSnapshot).toHaveBeenCalledExactlyOnceWith(h.snapshot, { kind: 'selection-anchor' })
  expect(h.pasteContent).not.toHaveBeenCalled()
})

test('Board images and text create a PasteAgent using the captured placement', async () => {
  const h = setup(), file = new File(['png'], 'shot.png', { type: 'image/png' })
  const paste = event(clipboard('caption', [file]))
  h.onPaste(paste)
  expect(paste.defaultPrevented).toBe(true)
  await flush()
  expect(upload).toHaveBeenCalledWith([file], expect.stringMatching(/^paste-agent-/))
  expect(h.pasteContent).toHaveBeenCalledWith('caption', [{ path: '/shot.png', kind: 'image' }], { kind: 'selection-anchor' })
})

test('inactive Board, editors, dialogs and handled events cannot copy or paste nodes', () => {
  const h = setup(), data = clipboard('text')
  h.active.mockReturnValue(false)
  h.onCopy(event(data)); h.onPaste(event(data))
  h.active.mockReturnValue(true)
  h.onCopy(event(data, new ElementStub(true))); h.onPaste(event(data, new ElementStub(true)))
  const handled = event(data); handled.preventDefault()
  h.onCopy(handled); h.onPaste(handled)
  vi.mocked(document.querySelector).mockReturnValue({} as Element)
  h.onCopy(event(data)); h.onPaste(event(data))
  expect(h.makeSnapshot).not.toHaveBeenCalled()
  expect(h.pasteContent).not.toHaveBeenCalled()
  expect(h.pasteSnapshot).not.toHaveBeenCalled()
})

test('selected conversation text is never replaced with a node clipboard marker', () => {
  const h = setup()
  vi.mocked(window.getSelection).mockReturnValue({ isCollapsed: false, toString: () => 'selected text' } as Selection)
  const copy = event(clipboard('original'))
  h.onCopy(copy)
  expect(copy.defaultPrevented).toBe(false)
  expect(h.makeSnapshot).not.toHaveBeenCalled()
})

test('invalid node markers report an error without creating a PasteAgent', () => {
  const h = setup(), paste = event(clipboard(`${BOARD_NODES_CLIPBOARD_TEXT_PREFIX}{}`))
  h.onPaste(paste)
  expect(paste.defaultPrevented).toBe(true)
  expect(h.setError).toHaveBeenCalledWith(expect.stringContaining('protocol'))
  expect(h.pasteContent).not.toHaveBeenCalled()
})

test('Board upload errors are reported, not silently retried as text', async () => {
  const h = setup()
  upload.mockRejectedValueOnce(new Error('upload failed'))
  h.onPaste(event(clipboard('caption', [new File(['png'], 'shot.png', { type: 'image/png' })])))
  await flush()
  expect(h.setError).toHaveBeenLastCalledWith('upload failed')
  expect(h.pasteContent).not.toHaveBeenCalled()
})

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, provide, ref } from 'vue'
import MentionTextInput from '../src/components/MentionTextInput.vue'
import { fileMentionText } from '../src/fileMentions'
import { composerTextInput } from '../src/composables/composerTextInput'
import { mentionFragment, mentionSelection, readMentionDom, setMentionSelection } from '../src/composables/fileMentionDom'
import { memoryFileContextKey, memoryFilePreviewKey } from '../src/composables/useMemoryFilePreview'
import { useMessageAttachments } from '../src/composables/useMessageAttachments'
import type { MessageAttachment } from '../src/composables/messageAttachments'

vi.mock('../src/uploadApi', () => ({ uploadFiles: vi.fn(async () => ({ files: [] })) }))

const disposers: (() => void)[] = []
beforeEach(() => {
  // happy-dom models ranges but leaves native editing/undo to real browser tests.
  Object.defineProperty(document, 'execCommand', { configurable: true, writable: true, value: vi.fn(() => true) })
})
afterEach(() => {
  disposers.splice(0).forEach(dispose => dispose())
  document.body.replaceChildren()
  vi.restoreAllMocks()
})

function mount(text: string, paste?: (event: ClipboardEvent) => void) {
  const value = ref(text), disabled = ref(false), readonly = ref(false)
  const preview = vi.fn(async () => {})
  const host = document.createElement('div')
  document.body.append(host)
  const app = createApp({ setup() {
    provide(memoryFileContextKey, () => ({ graphId: 'g', nodeId: 'n' }))
    provide(memoryFilePreviewKey, preview)
    return () => h(MentionTextInput, { modelValue: value.value, disabled: disabled.value, readonly: readonly.value,
      placeholder: 'Message', 'onUpdate:modelValue': text => { value.value = text }, onPaste: paste })
  } })
  app.mount(host)
  disposers.push(() => app.unmount())
  const root = host.querySelector<HTMLElement>('[role="textbox"]')!
  return { value, disabled, readonly, preview, root, input: composerTextInput(root)! }
}

describe('inline file reference DOM model', () => {
  it('shows a short, noneditable link with a tooltip and retains the entire outgoing path', async () => {
    const path = 'E:\\Project\\My App\\HealthComponent.cpp'
    const text = '检查 ' + fileMentionText(path) + '修复问题'
    const ui = mount(text)
    const link = ui.root.querySelector('a')!
    expect(link.textContent).toBe('HealthComponent.cpp')
    expect(link.title).toBe(path)
    expect(link.contentEditable).toBe('false')
    expect(link.href).toContain('graph_id=g')
    expect(ui.root.textContent).not.toContain('E:\\Project')
    expect(ui.input.value).toBe(text)
    link.click()
    await nextTick()
    expect(ui.preview).toHaveBeenCalledWith(path, { graphId: 'g', nodeId: 'n' }, undefined)
  })

  it('restores file labels after an external draft update and emits full paths when typing', async () => {
    const ui = mount('old draft')
    ui.value.value = '查看 ' + fileMentionText('/work/中文.md')
    await nextTick()
    expect(ui.root.querySelector('a')?.textContent).toBe('中文.md')
    ui.root.append(document.createTextNode('继续输入'))
    ui.root.dispatchEvent(new InputEvent('input', { bubbles: true }))
    expect(ui.value.value).toBe('查看 ' + fileMentionText('/work/中文.md') + '继续输入')
    expect(ui.root.querySelectorAll('a')).toHaveLength(1)
  })

  it.each(['@file', 'before @file after'])('keeps the caret after a reference across native insertion and model rendering: %s', async draft => {
    const ui = mount(draft)
    const start = draft.indexOf('@file')
    const reference = fileMentionText('/work/中文 file.ts')
    ui.root.focus()
    vi.spyOn(document, 'execCommand').mockImplementation((_command, _show, html) => {
      const range = document.getSelection()!.getRangeAt(0)
      range.deleteContents()
      range.insertNode(range.createContextualFragment(String(html)))
      // A native editor may leave its range at the start of the inserted atom.
      setMentionSelection(ui.root, start, start)
      ui.root.dispatchEvent(new InputEvent('input', { bubbles: true }))
      // Chromium/WebView can report false despite having completed the edit.
      return false
    })
    ui.input.replaceRange(reference, start, start + '@file'.length)
    const caret = start + reference.length
    expect(mentionSelection(ui.root)).toEqual({ start: caret, end: caret })
    await nextTick()
    expect(mentionSelection(ui.root)).toEqual({ start: caret, end: caret })
    const range = document.getSelection()!.getRangeAt(0)
    range.insertNode(document.createTextNode('继续输入'))
    ui.root.dispatchEvent(new InputEvent('input', { bubbles: true }))
    expect(ui.value.value).toBe(draft.slice(0, start) + reference + '继续输入' + draft.slice(start + '@file'.length))
  })

  it('preserves the insertion caret when rendering reconciles browser-normalized whitespace', async () => {
    const ui = mount('@file')
    const reference = fileMentionText('/work/a.ts')
    ui.root.focus()
    vi.spyOn(document, 'execCommand').mockImplementation((_command, _show, html) => {
      const range = document.getSelection()!.getRangeAt(0)
      range.deleteContents()
      const fragment = range.createContextualFragment(String(html))
      fragment.lastChild!.textContent = '\u00a0'
      range.insertNode(fragment)
      ui.root.dispatchEvent(new InputEvent('input', { bubbles: true }))
      return true
    })
    ui.input.replaceRange(reference, 0, '@file'.length)
    // The mention picker submits the canonical draft after the native input event.
    ui.value.value = reference
    setMentionSelection(ui.root, 0, 0)
    await nextTick()
    expect(ui.input.value).toBe(reference)
    expect(mentionSelection(ui.root)).toEqual({ start: reference.length, end: reference.length })
    expect(document.getSelection()?.isCollapsed).toBe(true)
  })

  it('reports failed native edits when their DOM result does not match the requested insertion', () => {
    const ui = mount('@file')
    vi.spyOn(document, 'execCommand').mockReturnValue(false)
    expect(() => ui.input.replaceRange(fileMentionText('/work/a.ts'), 0, 5)).toThrow('could not insert')
    expect(ui.input.value).toBe('@file')
  })

  it('maps caret and selection offsets to the full path before and after an atomic token', () => {
    const reference = fileMentionText('/work/a.ts')
    const ui = mount('before ' + reference + 'after')
    for (const position of [0, 3, 7, 7 + reference.length - 1, ui.input.value.length]) {
      ui.input.setSelectionRange(position, position)
      expect(mentionSelection(ui.root)).toEqual({ start: position, end: position })
    }
    ui.input.setSelectionRange(7, 7 + reference.length - 1)
    expect(document.getSelection()?.toString()).toBe('a.ts')
    expect(ui.input.value.slice(ui.input.selectionStart, ui.input.selectionEnd)).toBe(reference.slice(0, -1))
    expect(composerTextInput(ui.root.querySelector('a')!)).toBe(ui.input)
  })

  it('handles browser line blocks and filler BRs without losing caret offsets at a real break', () => {
    const root = document.createElement('div')
    document.body.append(root)
    root.innerHTML = 'a<br>b<br>'
    expect(readMentionDom(root)).toBe('a\nb')
    const range = document.createRange()
    range.setStart(root.childNodes[2]!, 0)
    range.collapse(true)
    document.getSelection()!.removeAllRanges()
    document.getSelection()!.addRange(range)
    expect(mentionSelection(root)).toEqual({ start: 2, end: 2 })
    root.innerHTML = '<div>one</div><div>two</div><div><br></div>'
    expect(readMentionDom(root)).toBe('one\ntwo\n')
    setMentionSelection(root, 4, 7)
    expect(mentionSelection(root)).toEqual({ start: 4, end: 7 })
    root.innerHTML = '<br>'
    expect(readMentionDom(root)).toBe('')
  })

  it('creates text safely and never parses HTML pasted into a file name or normal prose', () => {
    const text = '<img src=x onerror=alert(1)> ' + fileMentionText('/work/<script>.ts')
    const root = document.createElement('div')
    root.append(mentionFragment(text, path => '/preview?path=' + encodeURIComponent(path)))
    expect(readMentionDom(root)).toBe(text)
    expect(root.querySelector('img, script')).toBeNull()
    expect(root.querySelector('a span')?.textContent).toBe('<script>.ts')
  })

  it('copies the serialized reference instead of dropping the hidden path', () => {
    const text = fileMentionText('/work/shared/a.ts') + 'body'
    const ui = mount(text)
    ui.input.setSelectionRange(0, text.length)
    const data = new DataTransfer()
    ui.root.dispatchEvent(new ClipboardEvent('copy', { clipboardData: data, bubbles: true, cancelable: true }))
    expect(data.getData('text/plain')).toBe(text)
  })

  it('pastes attachment captions at the rich editor caret instead of appending them after the draft', async () => {
    const reference = fileMentionText('/work/a.ts')
    const text = ref('before ' + reference + 'after')
    const attachments = ref<MessageAttachment[]>([])
    const host = document.createElement('div')
    document.body.append(host)
    const app = createApp({ setup() {
      const shared = useMessageAttachments({ text, attachments, context: () => 'node', onError: message => { throw new Error(message) } })
      return () => h(MentionTextInput, { modelValue: text.value,
        'onUpdate:modelValue': value => { text.value = value }, onPaste: shared.paste })
    } })
    app.mount(host); disposers.push(() => app.unmount())
    const root = host.querySelector<HTMLElement>('[role="textbox"]')!
    const input = composerTextInput(root)!
    const position = ('before ' + reference).length
    input.setSelectionRange(position, position)
    const data = new DataTransfer()
    data.items.add(new File(['image'], 'image.png', { type: 'image/png' }))
    data.setData('text/plain', 'caption ')
    root.dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }))
    await nextTick()
    await new Promise(resolve => requestAnimationFrame(resolve))
    expect(text.value).toBe('before ' + reference + 'caption after')
    expect(input.selectionStart).toBe(position + 'caption '.length)
    expect(root.querySelector('a')?.textContent).toBe('a.ts')
  })

  it('lets attachment paste handlers claim files, then inserts other clipboard content as plain text', () => {
    const claim = vi.fn((event: ClipboardEvent) => event.preventDefault())
    const ui = mount('body', claim)
    const command = vi.spyOn(document, 'execCommand').mockReturnValue(true)
    const data = new DataTransfer()
    data.setData('text/html', '<b>Bold</b>')
    data.setData('text/plain', 'Bold')
    ui.root.dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }))
    expect(command).not.toHaveBeenCalled()
    claim.mockImplementation(() => {})
    ui.root.dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }))
    expect(command).toHaveBeenCalledWith('insertHTML', false, 'Bold')
  })

  it('inserts token HTML through a native undoable edit and refuses edits while disabled or readonly', async () => {
    const ui = mount('@a')
    const command = vi.spyOn(document, 'execCommand').mockReturnValue(true)
    ui.input.replaceRange(fileMentionText('/work/a.ts'), 0, 2)
    expect(command).toHaveBeenCalledOnce()
    expect(command.mock.calls[0]![0]).toBe('insertHTML')
    expect(command.mock.calls[0]![2]).toContain('contenteditable="false"')
    command.mockClear()
    ui.disabled.value = true
    await nextTick()
    ui.input.replaceRange('x', 0, 0)
    expect(command).not.toHaveBeenCalled()
    expect(ui.root.getAttribute('contenteditable')).toBe('false')
    ui.disabled.value = false; ui.readonly.value = true
    await nextTick()
    ui.input.replaceRange('x', 0, 0)
    expect(command).not.toHaveBeenCalled()
  })
})

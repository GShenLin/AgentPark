import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createApp, h, nextTick, ref } from 'vue'
import MessageComposer from '../src/components/MessageComposer.vue'
import { composerTextInput } from '../src/composables/composerTextInput'
import { fileMentionText, listNodeFileChoices } from '../src/fileMentions'
import { listNodeSkillChoices } from '../src/skillMentions'

vi.mock('../src/fileMentions', async original => ({
  ...await original<typeof import('../src/fileMentions')>(), listNodeFileChoices: vi.fn(),
}))
vi.mock('../src/skillMentions', async original => ({
  ...await original<typeof import('../src/skillMentions')>(), listNodeSkillChoices: vi.fn(),
}))

const disposers: (() => void)[] = []
const result = { root: '/work', files: [], indexing: false, truncated: false, indexed_count: 0, error: null }

beforeEach(() => {
  vi.useFakeTimers()
  vi.mocked(listNodeSkillChoices).mockReset().mockResolvedValue([])
  vi.mocked(listNodeFileChoices).mockReset().mockResolvedValue(result)
  Object.defineProperty(document, 'execCommand', { configurable: true, value: vi.fn((_command, _show, html: string) => {
    // Simulate the native DOM edit + input event; key propagation uses real DOM.
    const root = document.activeElement!
    const range = document.getSelection()!.getRangeAt(0)
    range.deleteContents()
    const fragment = range.createContextualFragment(html)
    const last = fragment.lastChild
    range.insertNode(fragment)
    if (last) range.setStartAfter(last)
    range.collapse(true)
    document.getSelection()!.removeAllRanges()
    document.getSelection()!.addRange(range)
    root.dispatchEvent(new InputEvent('input', { bubbles: true }))
    return true
  }) })
})

afterEach(() => {
  disposers.splice(0).forEach(dispose => dispose())
  document.body.replaceChildren()
  vi.useRealTimers()
})

async function mount(text = '@') {
  const draft = ref(text)
  const send = vi.fn()
  const host = document.createElement('div')
  document.body.append(host)
  const app = createApp({ render: () => h(MessageComposer, {
    inputText: draft.value, 'onUpdate:inputText': text => { draft.value = text },
    attachments: [], selectedSkills: [], skillTarget: { graphId: 'g', nodeId: 'n' },
    canSend: true, isUploadingFiles: false, onSend: send,
  }) })
  app.mount(host)
  disposers.push(() => app.unmount())
  const root = host.querySelector<HTMLElement>('[role="textbox"]')!
  root.focus()
  const input = composerTextInput(root)!
  await vi.advanceTimersByTimeAsync(1)
  input.setSelectionRange(text.length, text.length)
  root.dispatchEvent(new InputEvent('input', { bubbles: true }))
  function key(key: string, options: KeyboardEventInit = {}) {
    const event = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true, ...options })
    root.dispatchEvent(event)
    return event
  }
  return { root, draft, send, key }
}

test('arrows choose the highlighted file; Enter confirms it and a later Enter sends', async () => {
  vi.mocked(listNodeFileChoices).mockResolvedValue({ ...result, indexed_count: 3,
    files: ['a.ts', 'b.ts', 'c.ts'].map(name => ({ name, relative_path: name, path: '/work/' + name })) })
  const ui = await mount()
  await vi.advanceTimersByTimeAsync(80)
  ui.key('ArrowDown'); ui.key('ArrowDown'); ui.key('ArrowUp')
  await nextTick()
  expect(document.querySelector('[role="option"][aria-selected="true"]')?.textContent).toContain('b.ts')
  expect(ui.key('Enter').defaultPrevented).toBe(true)
  await nextTick()
  expect(ui.send).not.toHaveBeenCalled()
  expect(ui.draft.value).toBe(fileMentionText('/work/b.ts'))
  expect(ui.root.querySelector('a')?.textContent).toBe('b.ts')
  const input = composerTextInput(ui.root)!
  expect(input.selectionStart).toBe(ui.draft.value.length)
  expect(input.selectionEnd).toBe(ui.draft.value.length)
  expect(document.querySelector('[role="listbox"]')).toBeNull()
  ui.key('Enter', { repeat: true })
  expect(ui.send).not.toHaveBeenCalled()
  ui.key('Enter')
  expect(ui.send).toHaveBeenCalledOnce()
})

test.each(['Enter', 'Tab', 'click'])('%s confirmation leaves typing after the file, before the existing suffix', async action => {
  vi.mocked(listNodeFileChoices).mockResolvedValue({ ...result, indexed_count: 1,
    files: [{ name: 'a.ts', relative_path: 'a.ts', path: '/work/a.ts' }] })
  const ui = await mount('before @a after')
  const input = composerTextInput(ui.root)!
  input.setSelectionRange('before @a'.length, 'before @a'.length)
  ui.root.dispatchEvent(new InputEvent('input', { bubbles: true }))
  await vi.advanceTimersByTimeAsync(80)
  if (action === 'click') document.querySelector<HTMLButtonElement>('[role="option"]')!.click()
  else ui.key(action)
  await nextTick()
  const caret = ('before ' + fileMentionText('/work/a.ts')).length
  expect(input.selectionStart).toBe(caret)
  expect(input.selectionEnd).toBe(caret)
  document.execCommand('insertHTML', false, 'continue')
  await nextTick()
  expect(ui.draft.value).toBe('before ' + fileMentionText('/work/a.ts') + 'continue after')
  expect(ui.send).not.toHaveBeenCalled()
})

test('Enter cannot send an open mention when the search has no matching files', async () => {
  const ui = await mount('@missing')
  await vi.advanceTimersByTimeAsync(80)
  expect(document.querySelector('[role="listbox"]')).not.toBeNull()
  expect(ui.key('Enter').defaultPrevented).toBe(true)
  expect(ui.send).not.toHaveBeenCalled()
  expect(ui.draft.value).toBe('@missing')
})

test('Enter cannot send while choices are still loading', async () => {
  const ui = await mount('@loading')
  expect(ui.key('Enter').defaultPrevented).toBe(true)
  expect(ui.send).not.toHaveBeenCalled()
})

test('the send handler respects a key event already consumed by another editor control', async () => {
  const ui = await mount('draft')
  await nextTick()
  const event = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true })
  event.preventDefault()
  ui.root.dispatchEvent(event)
  expect(ui.send).not.toHaveBeenCalled()
})

test('Shift+Enter and IME confirmation are not turned into sends', async () => {
  const ui = await mount('@')
  await vi.advanceTimersByTimeAsync(80)
  ui.key('Enter', { shiftKey: true })
  ui.key('Enter', { isComposing: true })
  expect(ui.send).not.toHaveBeenCalled()
})

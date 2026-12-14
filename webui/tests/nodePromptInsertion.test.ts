// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, reactive } from 'vue'
import { getPrompt, listPrompts } from '../src/api'
import { setLocale } from '../src/i18n'
import NodeConfigFields from '../src/components/agent-board/NodeConfigFields.vue'

vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  getPrompt: vi.fn(),
  listPrompts: vi.fn(),
}))

let unmount: (() => void) | undefined
beforeEach(() => {
  setLocale('en-US')
  vi.mocked(listPrompts).mockResolvedValue(['first.txt', 'second.txt'])
  vi.mocked(getPrompt).mockImplementation(async (_, filename) => filename === 'first.txt' ? '片段一\n' : '片段二')
})
afterEach(() => {
  unmount?.()
  document.body.replaceChildren()
  vi.clearAllMocks()
})

async function settle() {
  await Promise.resolve()
  await nextTick()
  await Promise.resolve()
  await nextTick()
}

function mount() {
  const fields = reactive<Record<string, string>>({ instruction: '指令前后', system_prompt: '系统前后' })
  const update = vi.fn((key: string, value: string) => { fields[key] = value })
  const error = vi.fn()
  const host = document.createElement('div')
  document.body.append(host)
  const app = createApp({ render: () => h(NodeConfigFields, {
    typeId: 'agent_node', fields, providers: [], availableTools: [], enablePromptLibrary: true,
    schema: { instruction: { type: 'text' }, system_prompt: { type: 'text' } },
    'onUpdate-field': update, 'onField-error': error,
  }) })
  app.mount(host)
  unmount = () => app.unmount()
  const editors = [...host.querySelectorAll<HTMLTextAreaElement>('textarea')]
  const editor = (key: string) => editors.find(input => input.value === fields[key])!
  const load = async (input: HTMLTextAreaElement, filename = 'first.txt') => {
    const field = input.closest('.field')!
    field.querySelectorAll<HTMLButtonElement>('.field-prompt-actions button')[1]!.click()
    await settle()
    const select = field.querySelector<HTMLSelectElement>('.field-prompt-library select')!
    select.value = filename
    select.dispatchEvent(new Event('change', { bubbles: true }))
    await nextTick()
    const button = field.querySelector<HTMLButtonElement>('.field-prompt-confirm')!
    button.focus()
    button.click()
    await settle()
  }
  return { fields, update, error, editor, load }
}

describe('shared prompt library insertion', () => {
  it.each(['instruction', 'system_prompt'])('inserts multiple fragments at the caret in %s', async key => {
    const ui = mount()
    const input = ui.editor(key)
    const original = input.value
    input.focus()
    input.setSelectionRange(2, 2)
    await ui.load(input)
    expect(input.value).toBe(original.slice(0, 2) + '片段一\n' + original.slice(2))
    expect(ui.fields[key]).toBe(input.value)
    expect(ui.update).toHaveBeenLastCalledWith(key, input.value, 'explicit')
    expect(document.activeElement).toBe(input)
    expect(input.selectionStart).toBe(6)
    await ui.load(input, 'second.txt')
    expect(input.value).toBe(original.slice(0, 2) + '片段一\n片段二' + original.slice(2))
    expect(input.selectionStart).toBe(9)
    expect(ui.error.mock.calls.every(([message]) => message === '')).toBe(true)
  })

  it('appends when no caret has been placed and loads into empty fields', async () => {
    const ui = mount()
    const input = ui.editor('system_prompt')
    await ui.load(input)
    expect(input.value).toBe('系统前后片段一\n')
    ui.fields.instruction = ''
    await nextTick()
    const empty = ui.editor('instruction')
    await ui.load(empty)
    expect(empty.value).toBe('片段一\n')
  })

  it('preserves selected text and the other prompt field', async () => {
    const ui = mount()
    const input = ui.editor('instruction')
    input.focus()
    input.setSelectionRange(0, 2)
    await ui.load(input)
    expect(input.value).toBe('指令片段一\n前后')
    expect(ui.fields.system_prompt).toBe('系统前后')
  })

  it('retains the caret from the expanded editor', async () => {
    const ui = mount()
    const input = ui.editor('system_prompt')
    input.focus()
    input.setSelectionRange(1, 1)
    input.closest('.expandable-textarea')!.querySelector<HTMLButtonElement>('button')!.click()
    await settle()
    const expanded = document.querySelector<HTMLTextAreaElement>('.expandable-textarea__editor')!
    expect(expanded.selectionStart).toBe(1)
    expanded.setSelectionRange(3, 3)
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }))
    await settle()
    await ui.load(input)
    expect(input.value).toBe('系统前片段一\n后')
  })

  it('keeps text and caret when loading fails', async () => {
    const ui = mount()
    const input = ui.editor('instruction')
    input.setSelectionRange(1, 1)
    vi.mocked(getPrompt).mockRejectedValueOnce(new Error('Cannot read prompt'))
    await ui.load(input)
    expect(input.value).toBe('指令前后')
    expect(input.selectionStart).toBe(1)
    expect(ui.error).toHaveBeenLastCalledWith('Cannot read prompt')
  })
})

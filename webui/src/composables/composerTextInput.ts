/** Shared caret/edit contract for native textareas and the file mention editor. */
export interface ComposerTextInput {
  readonly value: string
  readonly selectionStart: number
  readonly selectionEnd: number
  focus(options?: FocusOptions): void
  setSelectionRange(start: number, end: number): void
  getBoundingClientRect(): DOMRect
  replaceRange(text: string, start: number, end: number): void
}

const editors = new WeakMap<EventTarget, ComposerTextInput>()

export function registerComposerTextInput(element: HTMLElement, input: ComposerTextInput) {
  editors.set(element, input)
  return () => editors.delete(element)
}

export function composerTextInput(target: EventTarget | null): ComposerTextInput | null {
  if (!target) return null
  const registered = editors.get(target)
  if (registered) return registered
  if (target instanceof HTMLTextAreaElement) {
    let adapter = editors.get(target)
    if (!adapter) {
      const textarea = target
      adapter = {
        get value() { return textarea.value },
        get selectionStart() { return textarea.selectionStart },
        get selectionEnd() { return textarea.selectionEnd },
        focus: options => textarea.focus(options),
        setSelectionRange: (start, end) => textarea.setSelectionRange(start, end),
        getBoundingClientRect: () => textarea.getBoundingClientRect(),
        replaceRange(text, start, end) {
          textarea.setRangeText(text, start, end, 'end')
          textarea.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }))
        },
      }
      editors.set(target, adapter)
    }
    return adapter
  }
  if (typeof Node !== 'undefined' && target instanceof Node && target.parentElement) return composerTextInput(target.parentElement)
  return null
}

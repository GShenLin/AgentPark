import type { InjectionKey } from 'vue'

export const NEW_SIDE_CHAT_SESSION = '__new__'

export type SelectionQuoteKind = 'text' | 'code'

export type SelectionCodeQuote = {
  filePath?: string
  language?: string
  lineLabel?: string
}

export type SelectionContextMenuTarget = {
  text: string
  copyText?: string
  kind?: SelectionQuoteKind
  code?: SelectionCodeQuote
  defaultPrompt?: string
}

export type SelectionSideChatPayload = {
  text: string
  kind?: SelectionQuoteKind
  code?: SelectionCodeQuote
  defaultPrompt?: string
  sourceGraphId?: string
  sourceNodeId?: string
}

export type SelectionSideChatRequest = SelectionSideChatPayload & {
  nonce: number
}

export type SelectionSideChatOpenFn = (request: SelectionSideChatPayload) => void

export const SelectionSideChatOpenKey: InjectionKey<SelectionSideChatOpenFn> = Symbol('SelectionSideChatOpenKey')

export type SelectionSendPreference = {
  graphId: string
  nodeId: string
}

export type ContextMenuTouchState = {
  active: boolean
  lastEndedAt: number
}

type TouchAwareContextMenuEvent = MouseEvent & {
  pointerType?: string
  sourceCapabilities?: { firesTouchEvents?: boolean } | null
}

const RECENT_TOUCH_WINDOW_MS = 1000

export function isTouchInitiatedContextMenu(
  event: MouseEvent,
  touchState: ContextMenuTouchState,
  now = Date.now(),
): boolean {
  const pointerEvent = event as TouchAwareContextMenuEvent
  if (pointerEvent.pointerType === 'touch') return true
  if (pointerEvent.pointerType === 'mouse') return false
  if (pointerEvent.sourceCapabilities?.firesTouchEvents) return true
  if (touchState.active) return true
  return touchState.lastEndedAt > 0 && now - touchState.lastEndedAt < RECENT_TOUCH_WINDOW_MS
}

const PREFERENCE_STORAGE_KEY = 'agentpark:selection-send-preference'
const PANEL_WIDTH_STORAGE_KEY = 'agentpark:selection-side-chat-width'
export const DEFAULT_SIDE_CHAT_WIDTH = 420
export const MIN_SIDE_CHAT_WIDTH = 320
export const MAX_SIDE_CHAT_WIDTH = 760

function isInsideContainer(container: HTMLElement, node: Node | null): boolean {
  if (!node) return false
  if (node === container) return true
  return container.contains(node)
}

export function readSelectionFromContainer(container: HTMLElement | null): string {
  if (!container || typeof window === 'undefined' || typeof window.getSelection !== 'function') return ''
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) return ''
  for (let i = 0; i < selection.rangeCount; i += 1) {
    const range = selection.getRangeAt(i)
    if (!isInsideContainer(container, range.startContainer) || !isInsideContainer(container, range.endContainer)) {
      return ''
    }
  }
  return selection.toString().trim()
}

export type ComposeSelectionOptions = {
  kind?: SelectionQuoteKind
  code?: SelectionCodeQuote
}

export function normalizeCodeExcerpt(text: string): string {
  const lines = text.replace(/\r\n?/g, '\n').split('\n')
  let start = 0
  let end = lines.length
  while (start < end && !lines[start]!.trim()) start += 1
  while (end > start && !lines[end - 1]!.trim()) end -= 1
  return lines.slice(start, end).join('\n')
}

function codeFenceFor(content: string): string {
  let longest = 0
  const matches = content.match(/`+/g)
  if (matches) {
    for (const run of matches) {
      if (run.length > longest) longest = run.length
    }
  }
  return '`'.repeat(Math.max(3, longest + 1))
}

export function formatCodeQuoteLabel(code?: SelectionCodeQuote): string {
  if (!code) return ''
  const parts: string[] = []
  if (code.filePath?.trim()) parts.push(code.filePath.trim())
  if (code.lineLabel?.trim()) parts.push(code.lineLabel.trim())
  return parts.join(' · ')
}

export function composeSelectionMessage(
  selectedText: string,
  customPrompt: string,
  defaultPrompt: string,
  options?: ComposeSelectionOptions,
): string {
  const prompt = customPrompt.trim() || defaultPrompt.trim()
  if (options?.kind === 'code') {
    const excerpt = normalizeCodeExcerpt(selectedText)
    if (!excerpt) return prompt
    const fence = codeFenceFor(excerpt)
    const lang = options.code?.language?.trim() || ''
    const headerParts: string[] = []
    if (options.code?.filePath?.trim()) headerParts.push(`\`${options.code.filePath.trim()}\``)
    if (options.code?.lineLabel?.trim()) headerParts.push(`(${options.code.lineLabel.trim()})`)
    const header = headerParts.length ? `${headerParts.join(' ')}\n` : ''
    const fenced = `${header}${fence}${lang}\n${excerpt}\n${fence}`
    return prompt ? `${fenced}\n\n${prompt}` : fenced
  }
  const excerpt = selectedText.trim()
  if (!excerpt) return prompt
  const quoted = excerpt
    .split(/\r?\n/)
    .map(line => (line ? `> ${line}` : '>'))
    .join('\n')
  return prompt ? `${quoted}\n\n${prompt}` : quoted
}

export function readSelectionSendPreference(): Partial<SelectionSendPreference> {
  if (typeof window === 'undefined') return {}
  try {
    const raw = window.localStorage.getItem(PREFERENCE_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as Record<string, unknown>
    if (!parsed || typeof parsed !== 'object') return {}
    const result: Partial<SelectionSendPreference> = {}
    if (typeof parsed.graphId === 'string' && parsed.graphId.trim()) result.graphId = parsed.graphId.trim()
    if (typeof parsed.nodeId === 'string' && parsed.nodeId.trim()) result.nodeId = parsed.nodeId.trim()
    return result
  } catch {
    return {}
  }
}

export function saveSelectionSendPreference(preference: SelectionSendPreference) {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(PREFERENCE_STORAGE_KEY, JSON.stringify(preference))
  } catch {
    // Storage is optional.
  }
}

export function readSideChatWidth(): number {
  if (typeof window === 'undefined') return DEFAULT_SIDE_CHAT_WIDTH
  try {
    const raw = Number(window.localStorage.getItem(PANEL_WIDTH_STORAGE_KEY))
    if (Number.isFinite(raw) && raw >= MIN_SIDE_CHAT_WIDTH && raw <= MAX_SIDE_CHAT_WIDTH) {
      return Math.round(raw)
    }
  } catch {
    // Storage is optional.
  }
  return DEFAULT_SIDE_CHAT_WIDTH
}

export function saveSideChatWidth(width: number) {
  if (typeof window === 'undefined') return
  try {
    const clamped = Math.max(MIN_SIDE_CHAT_WIDTH, Math.min(MAX_SIDE_CHAT_WIDTH, Math.round(width)))
    window.localStorage.setItem(PANEL_WIDTH_STORAGE_KEY, String(clamped))
  } catch {
    // Storage is optional.
  }
}

import type { FileReadContext } from '../../api'

export type MarkdownViewMode = 'live' | 'source' | 'reading'

export type MarkdownFormatAction =
  | 'h1'
  | 'h2'
  | 'h3'
  | 'bold'
  | 'italic'
  | 'strike'
  | 'code'
  | 'codeBlock'
  | 'quote'
  | 'bulletList'
  | 'orderedList'
  | 'taskList'
  | 'link'
  | 'table'
  | 'hr'

export interface MarkdownDocumentContext {
  documentPath?: string
  fileContext?: FileReadContext | null
}

export const MARKDOWN_VIEW_MODE_STORAGE_KEY = 'agentpark:markdown-view-mode'
export const MARKDOWN_AUTOSAVE_STORAGE_KEY = 'agentpark:markdown-autosave'

export function isMarkdownFilePath(path: string): boolean {
  return /\.(md|markdown)$/i.test(String(path || '').trim())
}

export function readStoredMarkdownViewMode(): MarkdownViewMode {
  try {
    const raw = window.localStorage.getItem(MARKDOWN_VIEW_MODE_STORAGE_KEY)
    if (raw === 'live' || raw === 'source' || raw === 'reading') return raw
  } catch {
    // Ignore unavailable storage
  }
  return 'live'
}

export function writeStoredMarkdownViewMode(mode: MarkdownViewMode): void {
  try {
    window.localStorage.setItem(MARKDOWN_VIEW_MODE_STORAGE_KEY, mode)
  } catch {
    // Ignore unavailable storage
  }
}

export function readStoredMarkdownAutoSave(): boolean {
  try {
    return window.localStorage.getItem(MARKDOWN_AUTOSAVE_STORAGE_KEY) === 'true'
  } catch {
    return false
  }
}

export function writeStoredMarkdownAutoSave(enabled: boolean): void {
  try {
    window.localStorage.setItem(MARKDOWN_AUTOSAVE_STORAGE_KEY, enabled ? 'true' : 'false')
  } catch {
    // Ignore unavailable storage
  }
}

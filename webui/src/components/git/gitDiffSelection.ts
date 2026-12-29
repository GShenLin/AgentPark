import type { DiffRow, ParsedFilePatch } from '../../utils/responseMetadataDiff'
import { readSelectionFromContainer, type SelectionContextMenuTarget } from '../selectionSend'
import {
  extractModifiedBlockRows,
  formatDiffRowsAsUnified,
  formatLineRangeLabel,
  inferCodeLanguageFromPath,
} from './gitDiffFormat'

export {
  extractModifiedBlockRows,
  formatDiffRowsAsUnified,
  formatLineRangeLabel,
  inferCodeLanguageFromPath,
  isModifiedDiffRow,
} from './gitDiffFormat'

type DiffSide = 'before' | 'after'

type ResolvedCodeQuote = {
  text: string
  filePath: string
  language: string
  lineLabel: string
  isDiff: boolean
}

function asElement(node: Node | EventTarget | null): Element | null {
  if (!node) return null
  if (node instanceof Element) return node
  if (node instanceof Node) return node.parentElement
  return null
}

function isInsideContainer(container: HTMLElement, node: Node | null): boolean {
  if (!node) return false
  return node === container || container.contains(node)
}

function readCellIndices(cell: Element) {
  const patchEl = cell.closest<HTMLElement>('[data-diff-patch-index]')
  const hunkEl = cell.closest<HTMLElement>('[data-diff-hunk-index]')
  const rowEl = cell.closest<HTMLElement>('[data-diff-row-index]')
  const side = cell.getAttribute('data-diff-side')
  if (!patchEl || !hunkEl || !rowEl || (side !== 'before' && side !== 'after')) return null
  const patchIndex = Number(patchEl.dataset.diffPatchIndex)
  const hunkIndex = Number(hunkEl.dataset.diffHunkIndex)
  const rowIndex = Number(rowEl.dataset.diffRowIndex)
  if (!Number.isInteger(patchIndex) || !Number.isInteger(hunkIndex) || !Number.isInteger(rowIndex)) return null
  return { patchEl, patchIndex, hunkIndex, rowIndex, side: side as DiffSide }
}

function extractEdgeTextFromCode(codeEl: HTMLElement, range: Range, edge: 'start' | 'end'): string | null {
  const boundaryNode = edge === 'start' ? range.startContainer : range.endContainer
  const boundaryOffset = edge === 'start' ? range.startOffset : range.endOffset

  if (boundaryNode === codeEl || codeEl.contains(boundaryNode)) {
    const sub = document.createRange()
    if (edge === 'start') {
      sub.setStart(boundaryNode, boundaryOffset)
      sub.setEnd(codeEl, codeEl.childNodes.length)
    } else {
      sub.setStart(codeEl, 0)
      sub.setEnd(boundaryNode, boundaryOffset)
    }
    return sub.toString()
  }

  const position = codeEl.compareDocumentPosition(boundaryNode)
  if (edge === 'start') {
    if (position & Node.DOCUMENT_POSITION_PRECEDING) return codeEl.textContent ?? ''
    return null
  }
  if (position & Node.DOCUMENT_POSITION_FOLLOWING) return codeEl.textContent ?? ''
  return null
}

function extractDiffSelectionQuote(
  container: HTMLElement,
  patches: ParsedFilePatch[],
  lineEdits?: Record<number, string>,
): ResolvedCodeQuote | null {
  if (typeof window === 'undefined' || typeof window.getSelection !== 'function') return null
  const selection = window.getSelection()
  if (!selection || selection.isCollapsed || selection.rangeCount === 0) return null
  for (let i = 0; i < selection.rangeCount; i += 1) {
    const item = selection.getRangeAt(i)
    if (!isInsideContainer(container, item.startContainer) || !isInsideContainer(container, item.endContainer)) {
      return null
    }
  }

  const range = selection.getRangeAt(0)
  const startCell = asElement(range.startContainer)?.closest('[data-diff-side]') ?? null
  const endCell = asElement(range.endContainer)?.closest('[data-diff-side]') ?? null

  if (startCell && endCell) {
    const startMeta = readCellIndices(startCell)
    const endMeta = readCellIndices(endCell)
    if (startMeta && endMeta && startMeta.patchIndex === endMeta.patchIndex) {
      const patch = patches[startMeta.patchIndex]
      if (patch && startMeta.side === endMeta.side) {
        const side = startMeta.side
        const linePrefix = side === 'before' ? 'before ' : ''
        if (startCell === endCell) {
          const text = selection.toString()
          if (!text.trim()) return null
          const row = patch.hunks[startMeta.hunkIndex]?.rows[startMeta.rowIndex]
          const lineNumber = side === 'before' ? row?.before?.lineNumber : row?.after?.lineNumber
          return {
            text,
            filePath: patch.path,
            language: inferCodeLanguageFromPath(patch.path),
            lineLabel: lineNumber !== undefined ? formatLineRangeLabel([lineNumber], linePrefix) : '',
            isDiff: false,
          }
        }

        const allSideCells = Array.from(startMeta.patchEl.querySelectorAll<HTMLElement>(`[data-diff-side="${side}"]`))
        const startIdx = allSideCells.indexOf(startCell as HTMLElement)
        const endIdx = allSideCells.indexOf(endCell as HTMLElement)
        if (startIdx >= 0 && endIdx >= startIdx) {
          const lines: string[] = []
          const lineNumbers: number[] = []
          for (let i = startIdx; i <= endIdx; i += 1) {
            const cell = allSideCells[i]!
            if (cell.classList.contains('empty')) continue
            const codeEl = cell.querySelector<HTMLElement>('code')
            if (!codeEl) continue
            let textPart: string | null
            if (i === startIdx) {
              textPart = extractEdgeTextFromCode(codeEl, range, 'start')
            } else if (i === endIdx) {
              textPart = extractEdgeTextFromCode(codeEl, range, 'end')
              if (textPart === '') textPart = null
            } else {
              textPart = codeEl.textContent ?? ''
            }
            if (textPart === null) continue
            lines.push(textPart)
            const meta = readCellIndices(cell)
            if (meta) {
              const row = patch.hunks[meta.hunkIndex]?.rows[meta.rowIndex]
              const lineNumber = side === 'before' ? row?.before?.lineNumber : row?.after?.lineNumber
              if (lineNumber !== undefined) lineNumbers.push(lineNumber)
            }
          }
          const joined = lines.join('\n')
          if (joined.trim()) {
            return {
              text: joined,
              filePath: patch.path,
              language: inferCodeLanguageFromPath(patch.path),
              lineLabel: formatLineRangeLabel(lineNumbers, linePrefix),
              isDiff: false,
            }
          }
        }
      } else if (patch) {
        const allRows = Array.from(startMeta.patchEl.querySelectorAll<HTMLElement>('[data-diff-row-index]'))
        const startRowEl = startCell.closest<HTMLElement>('[data-diff-row-index]')
        const endRowEl = endCell.closest<HTMLElement>('[data-diff-row-index]')
        const startIdx = startRowEl ? allRows.indexOf(startRowEl) : -1
        const endIdx = endRowEl ? allRows.indexOf(endRowEl) : -1
        if (startIdx >= 0 && endIdx >= startIdx) {
          const selectedRows: DiffRow[] = []
          for (let i = startIdx; i <= endIdx; i += 1) {
            const rowEl = allRows[i]!
            const hunkEl = rowEl.closest<HTMLElement>('[data-diff-hunk-index]')
            const hunkIndex = hunkEl ? Number(hunkEl.dataset.diffHunkIndex) : -1
            const rowIndex = Number(rowEl.dataset.diffRowIndex)
            const row = patch.hunks[hunkIndex]?.rows[rowIndex]
            if (row) selectedRows.push(row)
          }
          if (selectedRows.length) {
            const formatted = formatDiffRowsAsUnified(selectedRows, lineEdits)
            if (formatted.text.trim()) {
              return {
                text: formatted.text,
                filePath: patch.path,
                language: 'diff',
                lineLabel: formatted.lineLabel,
                isDiff: true,
              }
            }
          }
        }
      }
    }
  }

  const fallback = readSelectionFromContainer(container)
  if (!fallback) return null
  const singlePath = patches.length === 1 ? patches[0]!.path : ''
  return {
    text: fallback,
    filePath: singlePath,
    language: inferCodeLanguageFromPath(singlePath),
    lineLabel: '',
    isDiff: false,
  }
}

function extractDiffClickBlockQuote(
  target: EventTarget | null,
  patches: ParsedFilePatch[],
  lineEdits?: Record<number, string>,
): ResolvedCodeQuote | null {
  const targetEl = asElement(target)
  if (!targetEl) return null
  const patchEl = targetEl.closest<HTMLElement>('[data-diff-patch-index]')
  const hunkEl = targetEl.closest<HTMLElement>('[data-diff-hunk-index]')
  if (!patchEl || !hunkEl) return null
  const patchIndex = Number(patchEl.dataset.diffPatchIndex)
  const hunkIndex = Number(hunkEl.dataset.diffHunkIndex)
  const patch = patches[patchIndex]
  const hunk = patch?.hunks[hunkIndex]
  if (!patch || !hunk || !hunk.rows.length) return null

  const rowEl = targetEl.closest<HTMLElement>('[data-diff-row-index]')
  const rowIndex = rowEl ? Number(rowEl.dataset.diffRowIndex) : -1
  const rows = Number.isInteger(rowIndex) && rowIndex >= 0
    ? extractModifiedBlockRows(hunk, rowIndex, lineEdits)
    : hunk.rows

  const formatted = formatDiffRowsAsUnified(rows, lineEdits)
  if (!formatted.text.trim()) return null
  return {
    text: formatted.text,
    filePath: patch.path,
    language: 'diff',
    lineLabel: formatted.lineLabel,
    isDiff: true,
  }
}

export function extractTextareaSelectionQuote(
  textarea: HTMLTextAreaElement,
  filePath: string,
  fixedLineNumber?: number,
): ResolvedCodeQuote | null {
  const start = textarea.selectionStart ?? 0
  const end = textarea.selectionEnd ?? 0
  if (end <= start) return null
  const selected = textarea.value.slice(start, end)
  if (!selected.trim()) return null

  let lineLabel = ''
  if (fixedLineNumber !== undefined) {
    lineLabel = formatLineRangeLabel([fixedLineNumber])
  } else {
    const beforeStart = textarea.value.slice(0, start)
    const beforeEnd = textarea.value.slice(0, end)
    const startLine = beforeStart.split('\n').length
    let endLine = beforeEnd.split('\n').length
    if (selected.endsWith('\n') && endLine > startLine) endLine -= 1
    lineLabel = formatLineRangeLabel([startLine, endLine])
  }

  return {
    text: selected,
    filePath,
    language: inferCodeLanguageFromPath(filePath),
    lineLabel,
    isDiff: false,
  }
}

export type GitDiffContextResolveOptions = {
  event: MouseEvent
  container: HTMLElement
  mode: 'diff' | 'edit'
  patches: ParsedFilePatch[]
  filePath: string
  lineEdits?: Record<number, string>
  changeDefaultPrompt: string
  codeDefaultPrompt: string
}

export function resolveGitDiffContextTarget(options: GitDiffContextResolveOptions): SelectionContextMenuTarget | null {
  const { event, container, mode, patches, filePath, lineEdits, changeDefaultPrompt, codeDefaultPrompt } = options
  const targetEl = asElement(event.target)

  if (mode === 'edit') {
    const textarea = targetEl?.closest<HTMLTextAreaElement>('textarea.git-editor-textarea')
    if (!textarea) return null
    const quote = extractTextareaSelectionQuote(textarea, filePath)
    if (!quote) return null
    return {
      text: quote.text,
      kind: 'code',
      code: {
        filePath: quote.filePath,
        language: quote.language,
        lineLabel: quote.lineLabel,
      },
      defaultPrompt: codeDefaultPrompt,
    }
  }

  const inlineTextarea = targetEl?.closest<HTMLTextAreaElement>('textarea.inline-line-editor')
  if (inlineTextarea) {
    const cell = inlineTextarea.closest('[data-diff-side]')
    const meta = cell ? readCellIndices(cell) : null
    const row = meta ? patches[meta.patchIndex]?.hunks[meta.hunkIndex]?.rows[meta.rowIndex] : undefined
    const quote = extractTextareaSelectionQuote(inlineTextarea, filePath, row?.after?.lineNumber)
    if (!quote) return null
    return {
      text: quote.text,
      kind: 'code',
      code: {
        filePath: quote.filePath,
        language: quote.language,
        lineLabel: quote.lineLabel,
      },
      defaultPrompt: codeDefaultPrompt,
    }
  }

  const selectionQuote = extractDiffSelectionQuote(container, patches, lineEdits)
  const quote = selectionQuote ?? extractDiffClickBlockQuote(event.target, patches, lineEdits)
  if (!quote) return null

  return {
    text: quote.text,
    kind: 'code',
    code: {
      filePath: quote.filePath || filePath,
      language: quote.language,
      lineLabel: quote.lineLabel,
    },
    defaultPrompt: quote.isDiff ? changeDefaultPrompt : codeDefaultPrompt,
  }
}

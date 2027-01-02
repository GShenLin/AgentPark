import type { EditorState, Range } from '@codemirror/state'
import { Decoration } from '@codemirror/view'
import type { SyntaxNodeRef } from '@lezer/common'
import { MathWidget } from './livePreviewWidgets'

export function selectionTouchesRange(state: EditorState, from: number, to: number): boolean {
  for (const range of state.selection.ranges) {
    if (range.from <= to && range.to >= from) return true
  }
  return false
}

export function selectionTouchesLines(state: EditorState, from: number, to: number): boolean {
  const startLine = state.doc.lineAt(from).from
  const endLine = state.doc.lineAt(to).to
  return selectionTouchesRange(state, startLine, endLine)
}

export function trimTrailingNewline(state: EditorState, from: number, to: number): number {
  let end = to
  while (end > from && state.doc.sliceString(end - 1, end) === '\n') {
    end -= 1
  }
  return end
}

export function isFullLineBlock(state: EditorState, from: number, to: number): boolean {
  return from === state.doc.lineAt(from).from && to === state.doc.lineAt(to).to
}

export function parseImageSyntax(raw: string): { alt: string; url: string; title: string } | null {
  const match = raw.match(/^!\[([^\]]*)\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+(?:"([^"]*)"|'([^']*)'))?\s*\)$/)
  if (!match) return null
  return {
    alt: match[1] ?? '',
    url: match[2] ?? match[3] ?? '',
    title: match[4] ?? match[5] ?? '',
  }
}

export function extractLinkParts(state: EditorState, node: SyntaxNodeRef) {
  const marks = node.node.getChildren('LinkMark')
  const urlNode = node.node.getChild('URL')
  if (marks.length < 4 || !urlNode) return null
  const openBracket = marks[0]!
  const closeBracket = marks[1]!
  if (state.doc.sliceString(openBracket.from, openBracket.to) !== '[') return null
  if (state.doc.sliceString(closeBracket.from, closeBracket.to) !== ']') return null
  const innerFrom = openBracket.to
  const innerTo = closeBracket.from
  if (innerTo <= innerFrom) return null
  let href = state.doc.sliceString(urlNode.from, urlNode.to).trim()
  if (href.startsWith('<') && href.endsWith('>')) href = href.slice(1, -1).trim()
  if (!href) return null
  return { innerFrom, innerTo, href }
}

export function addMathDecorations(
  state: EditorState,
  excludedRanges: Array<{ from: number; to: number }>,
  decorations: Range<Decoration>[],
) {
  const docText = state.doc.toString()
  if (!docText.includes('$') && !docText.includes('\\(') && !docText.includes('\\[')) return

  const isExcluded = (from: number, to: number) =>
    excludedRanges.some(range => from < range.to && to > range.from)

  const displayPatterns = [
    /\$\$([\s\S]+?)\$\$/g,
    /\\\[([\s\S]+?)\\\]/g,
  ]
  for (const pattern of displayPatterns) {
    for (const match of docText.matchAll(pattern)) {
      const from = match.index ?? 0
      const to = from + match[0].length
      const formula = String(match[1] ?? '').trim()
      if (!formula || isExcluded(from, to)) continue
      excludedRanges.push({ from, to })
      if (selectionTouchesLines(state, from, to)) continue
      const isMultiLine = match[0].includes('\n')
      if (isMultiLine && !isFullLineBlock(state, from, to)) continue
      decorations.push(
        Decoration.replace({
          widget: new MathWidget(formula, true, from),
          block: isMultiLine,
        }).range(from, to),
      )
    }
  }

  const inlinePatterns = [
    /(?<!\\)\$(?!\$)([^$\n]+?)(?<!\\)\$/g,
    /\\\(([^)\n]+?)\\\)/g,
  ]
  for (const pattern of inlinePatterns) {
    for (const match of docText.matchAll(pattern)) {
      const from = match.index ?? 0
      const to = from + match[0].length
      const formula = String(match[1] ?? '').trim()
      if (!formula || isExcluded(from, to)) continue
      if (selectionTouchesRange(state, from, to)) continue
      decorations.push(
        Decoration.replace({
          widget: new MathWidget(formula, false, from),
        }).range(from, to),
      )
    }
  }
}

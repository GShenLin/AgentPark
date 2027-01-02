import { syntaxTree } from '@codemirror/language'
import { Facet, Range, StateField, type EditorState, type Extension } from '@codemirror/state'
import { Decoration, EditorView, type DecorationSet } from '@codemirror/view'
import { t } from '../../i18n'
import type { MarkdownFileContext } from '../memoryMarkdown'
import {
  addMathDecorations,
  extractLinkParts,
  isFullLineBlock,
  parseImageSyntax,
  selectionTouchesLines,
  selectionTouchesRange,
  trimTrailingNewline,
} from './livePreviewHelpers'
import {
  BulletWidget,
  CodeFenceBadgeWidget,
  HorizontalRuleWidget,
  ImagePreviewWidget,
  RenderedBlockWidget,
  TaskCheckboxWidget,
} from './livePreviewWidgets'

export const markdownContextFacet = Facet.define<MarkdownFileContext, MarkdownFileContext>({
  combine: values => values[values.length - 1] ?? {},
})

const CALLOUT_PATTERN = /^>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]/i

export function buildLivePreviewDecorations(state: EditorState): DecorationSet {
  const decorations: Range<Decoration>[] = []
  const excludedForMath: Array<{ from: number; to: number }> = []
  const context = state.facet(markdownContextFacet)
  const linkHint = t('memory.file.linkClickHint')

  syntaxTree(state).iterate({
    enter(node) {
      const { name, from, to } = node

      if (name === 'FencedCode') {
        excludedForMath.push({ from, to })
        const firstLine = state.doc.lineAt(from)
        const lastLine = state.doc.lineAt(to)
        const activeBlock = selectionTouchesLines(state, from, to)

        for (let lineNo = firstLine.number; lineNo <= lastLine.number; lineNo += 1) {
          const line = state.doc.line(lineNo)
          const classes = ['cm-md-code-line']
          if (lineNo === firstLine.number) classes.push('cm-md-code-first')
          if (lineNo === lastLine.number) classes.push('cm-md-code-last')
          if (!activeBlock && (lineNo === firstLine.number || lineNo === lastLine.number)) {
            classes.push('cm-md-code-fence-collapsed')
          }
          decorations.push(Decoration.line({ class: classes.join(' ') }).range(line.from))
        }

        if (!activeBlock) {
          const openText = firstLine.text.trim()
          const langMatch = openText.match(/^(?:`{3,}|~{3,})\s*(\S*)/)
          const lang = langMatch?.[1] || ''
          if (firstLine.to > firstLine.from) {
            decorations.push(
              Decoration.replace({ widget: new CodeFenceBadgeWidget(lang) }).range(firstLine.from, firstLine.to),
            )
          }
          if (
            lastLine.number > firstLine.number
            && lastLine.to > lastLine.from
            && /^\s*(?:`{3,}|~{3,})\s*$/.test(lastLine.text)
          ) {
            decorations.push(Decoration.replace({}).range(lastLine.from, lastLine.to))
          }
        }
        return false
      }

      if (name === 'CodeBlock') {
        excludedForMath.push({ from, to })
        return false
      }

      if (name === 'Table') {
        const blockTo = trimTrailingNewline(state, from, to)
        if (blockTo > from && isFullLineBlock(state, from, blockTo) && !selectionTouchesLines(state, from, blockTo)) {
          excludedForMath.push({ from, to: blockTo })
          const raw = state.doc.sliceString(from, blockTo)
          decorations.push(
            Decoration.replace({
              widget: new RenderedBlockWidget(raw, 'table', context, from),
              block: true,
            }).range(from, blockTo),
          )
          return false
        }
        return
      }

      if (name === 'HTMLBlock') {
        const blockTo = trimTrailingNewline(state, from, to)
        const raw = state.doc.sliceString(from, blockTo)
        if (
          blockTo > from
          && isFullLineBlock(state, from, blockTo)
          && /<(?:img|picture|figure|table|details)\b/i.test(raw)
          && !selectionTouchesLines(state, from, blockTo)
        ) {
          excludedForMath.push({ from, to: blockTo })
          decorations.push(
            Decoration.replace({
              widget: new RenderedBlockWidget(raw, 'html', context, from),
              block: true,
            }).range(from, blockTo),
          )
          return false
        }
        return
      }

      if (name === 'HorizontalRule') {
        if (!selectionTouchesLines(state, from, to)) {
          decorations.push(
            Decoration.replace({ widget: new HorizontalRuleWidget() }).range(from, to),
          )
          return false
        }
        return
      }

      const headingMatch = name.match(/^ATXHeading([1-6])$/)
      if (headingMatch) {
        const level = headingMatch[1]
        const line = state.doc.lineAt(from)
        decorations.push(Decoration.line({ class: `cm-md-heading cm-md-h${level}` }).range(line.from))
        const activeLine = selectionTouchesLines(state, from, to)
        if (!activeLine) {
          const markNode = node.node.getChild('HeaderMark')
          if (markNode) {
            let hideTo = markNode.to
            if (state.doc.sliceString(hideTo, hideTo + 1) === ' ') hideTo += 1
            decorations.push(Decoration.replace({}).range(markNode.from, hideTo))
          }
          const trailingMarks = node.node.getChildren('HeaderMark')
          if (trailingMarks.length > 1) {
            const lastMark = trailingMarks[trailingMarks.length - 1]!
            decorations.push(Decoration.replace({}).range(lastMark.from, lastMark.to))
          }
        }
        return
      }

      if (name === 'Blockquote') {
        const firstLine = state.doc.lineAt(from)
        const lastLine = state.doc.lineAt(to)
        const calloutMatch = firstLine.text.trimStart().match(CALLOUT_PATTERN)
        const calloutType = calloutMatch ? calloutMatch[1]!.toLowerCase() : ''
        for (let lineNo = firstLine.number; lineNo <= lastLine.number; lineNo += 1) {
          const line = state.doc.line(lineNo)
          const classes = ['cm-md-blockquote']
          if (calloutType) classes.push('cm-md-callout', `cm-md-callout-${calloutType}`)
          decorations.push(Decoration.line({ class: classes.join(' ') }).range(line.from))
        }
        return
      }

      if (name === 'QuoteMark') {
        if (!selectionTouchesLines(state, from, to)) {
          let hideTo = to
          if (state.doc.sliceString(hideTo, hideTo + 1) === ' ') hideTo += 1
          decorations.push(Decoration.replace({}).range(from, hideTo))
        }
        return
      }

      if (name === 'Task') {
        const marker = node.node.getChild('TaskMarker')
        if (marker) {
          const markerText = state.doc.sliceString(marker.from, marker.to)
          const checked = /^\[[xX]\]$/.test(markerText)
          if (checked) {
            const line = state.doc.lineAt(from)
            decorations.push(Decoration.mark({ class: 'cm-md-task-done' }).range(marker.to, line.to))
          }
          if (!selectionTouchesRange(state, marker.from, marker.to)) {
            decorations.push(
              Decoration.replace({
                widget: new TaskCheckboxWidget(checked, marker.from, marker.to),
              }).range(marker.from, marker.to),
            )
          }
        }
        return
      }

      if (name === 'ListMark') {
        const text = state.doc.sliceString(from, to)
        if (!/^[-*+]$/.test(text)) return
        const parent = node.node.parent
        const isTaskItem = Boolean(parent?.getChild('Task'))
        if (isTaskItem) {
          if (!selectionTouchesRange(state, from, to + 1)) {
            let hideTo = to
            if (state.doc.sliceString(hideTo, hideTo + 1) === ' ') hideTo += 1
            decorations.push(Decoration.replace({}).range(from, hideTo))
          }
          return
        }
        if (!selectionTouchesLines(state, from, to)) {
          decorations.push(Decoration.replace({ widget: new BulletWidget() }).range(from, to))
        }
        return
      }

      if (name === 'StrongEmphasis') {
        decorations.push(Decoration.mark({ class: 'cm-md-strong' }).range(from, to))
        if (!selectionTouchesRange(state, from, to)) {
          for (const mark of node.node.getChildren('EmphasisMark')) {
            decorations.push(Decoration.replace({}).range(mark.from, mark.to))
          }
        }
        return
      }

      if (name === 'Emphasis') {
        decorations.push(Decoration.mark({ class: 'cm-md-em' }).range(from, to))
        if (!selectionTouchesRange(state, from, to)) {
          for (const mark of node.node.getChildren('EmphasisMark')) {
            decorations.push(Decoration.replace({}).range(mark.from, mark.to))
          }
        }
        return
      }

      if (name === 'Strikethrough') {
        decorations.push(Decoration.mark({ class: 'cm-md-strike' }).range(from, to))
        if (!selectionTouchesRange(state, from, to)) {
          for (const mark of node.node.getChildren('StrikethroughMark')) {
            decorations.push(Decoration.replace({}).range(mark.from, mark.to))
          }
        }
        return
      }

      if (name === 'InlineCode') {
        excludedForMath.push({ from, to })
        decorations.push(Decoration.mark({ class: 'cm-md-inline-code' }).range(from, to))
        if (!selectionTouchesRange(state, from, to)) {
          for (const mark of node.node.getChildren('CodeMark')) {
            decorations.push(Decoration.replace({}).range(mark.from, mark.to))
          }
        }
        return false
      }

      if (name === 'Image') {
        const raw = state.doc.sliceString(from, to)
        const parsed = parseImageSyntax(raw)
        if (!parsed) return
        if (!selectionTouchesRange(state, from, to)) {
          decorations.push(
            Decoration.replace({
              widget: new ImagePreviewWidget(parsed.url, parsed.alt, parsed.title, true, context, from),
            }).range(from, to),
          )
          return false
        }
        const line = state.doc.lineAt(to)
        decorations.push(
          Decoration.widget({
            widget: new ImagePreviewWidget(parsed.url, parsed.alt, parsed.title, false, context, from),
            side: 1,
            block: true,
          }).range(line.to),
        )
        return
      }

      if (name === 'Link') {
        const parts = extractLinkParts(state, node)
        if (!parts) return
        decorations.push(
          Decoration.mark({
            class: 'cm-md-link',
            attributes: { 'data-md-href': parts.href, title: `${parts.href} · ${linkHint}` },
          }).range(parts.innerFrom, parts.innerTo),
        )
        if (!selectionTouchesRange(state, from, to)) {
          decorations.push(Decoration.replace({}).range(from, parts.innerFrom))
          decorations.push(Decoration.replace({}).range(parts.innerTo, to))
        }
        return
      }

      if (name === 'URL' && node.node.parent?.name !== 'Link' && node.node.parent?.name !== 'Image') {
        const href = state.doc.sliceString(from, to)
        if (/^https?:\/\//i.test(href)) {
          decorations.push(
            Decoration.mark({
              class: 'cm-md-link',
              attributes: { 'data-md-href': href, title: `${href} · ${linkHint}` },
            }).range(from, to),
          )
        }
      }
    },
  })

  addMathDecorations(state, excludedForMath, decorations)

  return Decoration.set(decorations, true)
}

export const livePreviewField = StateField.define<DecorationSet>({
  create(state) {
    return buildLivePreviewDecorations(state)
  },
  update(value, tr) {
    if (tr.docChanged || tr.selection || tr.reconfigured) {
      return buildLivePreviewDecorations(tr.state)
    }
    return value
  },
  provide: field => EditorView.decorations.from(field),
})

export function createLivePreviewExtension(): Extension {
  return [livePreviewField]
}

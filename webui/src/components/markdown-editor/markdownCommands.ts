import { EditorSelection, type ChangeSpec, type StateCommand } from '@codemirror/state'
import type { KeyBinding } from '@codemirror/view'
import type { MarkdownFormatAction } from './types'

export function toggleInlineWrap(marker: string): StateCommand {
  return ({ state, dispatch }) => {
    const markerLen = marker.length
    const changes: ChangeSpec[] = []
    const selections: ReturnType<typeof EditorSelection.range>[] = []
    let offsetDelta = 0

    for (const range of state.selection.ranges) {
      const { from, to } = range
      const before = from >= markerLen ? state.doc.sliceString(from - markerLen, from) : ''
      const after = to + markerLen <= state.doc.length ? state.doc.sliceString(to, to + markerLen) : ''
      const selected = state.doc.sliceString(from, to)

      if (before === marker && after === marker) {
        changes.push({ from: from - markerLen, to: from, insert: '' })
        changes.push({ from: to, to: to + markerLen, insert: '' })
        const nextFrom = from - markerLen + offsetDelta
        const nextTo = to - markerLen + offsetDelta
        selections.push(EditorSelection.range(nextFrom, nextTo))
        offsetDelta -= markerLen * 2
      } else if (selected.length >= markerLen * 2 && selected.startsWith(marker) && selected.endsWith(marker)) {
        const inner = selected.slice(markerLen, selected.length - markerLen)
        changes.push({ from, to, insert: inner })
        const nextFrom = from + offsetDelta
        selections.push(EditorSelection.range(nextFrom, nextFrom + inner.length))
        offsetDelta -= markerLen * 2
      } else {
        changes.push({ from, to, insert: `${marker}${selected}${marker}` })
        const nextFrom = from + markerLen + offsetDelta
        selections.push(EditorSelection.range(nextFrom, nextFrom + selected.length))
        offsetDelta += markerLen * 2
      }
    }

    dispatch(state.update({
      changes,
      selection: EditorSelection.create(selections, state.selection.mainIndex),
      scrollIntoView: true,
    }))
    return true
  }
}

export function toggleHeadingLevel(level: 1 | 2 | 3): StateCommand {
  const prefix = `${'#'.repeat(level)} `
  return ({ state, dispatch }) => {
    const changes: ChangeSpec[] = []
    const seenLines = new Set<number>()

    for (const range of state.selection.ranges) {
      const startLine = state.doc.lineAt(range.from).number
      const endLine = state.doc.lineAt(range.to).number
      for (let lineNo = startLine; lineNo <= endLine; lineNo += 1) {
        if (seenLines.has(lineNo)) continue
        seenLines.add(lineNo)
        const line = state.doc.line(lineNo)
        const match = line.text.match(/^(#{1,6}\s+)/)
        const existingPrefix = match?.[1]
        if (existingPrefix === prefix) {
          changes.push({ from: line.from, to: line.from + existingPrefix.length, insert: '' })
        } else if (existingPrefix) {
          changes.push({ from: line.from, to: line.from + existingPrefix.length, insert: prefix })
        } else {
          changes.push({ from: line.from, to: line.from, insert: prefix })
        }
      }
    }

    if (!changes.length) return false
    dispatch(state.update({ changes, scrollIntoView: true }))
    return true
  }
}

export function toggleLinePrefix(kind: 'quote' | 'bulletList' | 'orderedList' | 'taskList'): StateCommand {
  return ({ state, dispatch }) => {
    const changes: ChangeSpec[] = []
    const seenLines = new Set<number>()
    let orderIndex = 1

    for (const range of state.selection.ranges) {
      const startLine = state.doc.lineAt(range.from).number
      const endLine = state.doc.lineAt(range.to).number
      for (let lineNo = startLine; lineNo <= endLine; lineNo += 1) {
        if (seenLines.has(lineNo)) continue
        seenLines.add(lineNo)
        const line = state.doc.line(lineNo)
        const indentMatch = line.text.match(/^(\s*)/)
        const indentLen = indentMatch?.[1]?.length ?? 0
        const rest = line.text.slice(indentLen)
        const insertAt = line.from + indentLen

        if (kind === 'quote') {
          const quoteMatch = rest.match(/^>\s?/)
          if (quoteMatch) {
            changes.push({ from: insertAt, to: insertAt + quoteMatch[0].length, insert: '' })
          } else {
            changes.push({ from: insertAt, to: insertAt, insert: '> ' })
          }
        } else if (kind === 'taskList') {
          const taskMatch = rest.match(/^[-*+]\s+\[[ xX]\]\s+/)
          if (taskMatch) {
            changes.push({ from: insertAt, to: insertAt + taskMatch[0].length, insert: '' })
          } else {
            const listMatch = rest.match(/^(?:[-*+]|\d+[.)])\s+/)
            changes.push({
              from: insertAt,
              to: insertAt + (listMatch ? listMatch[0].length : 0),
              insert: '- [ ] ',
            })
          }
        } else if (kind === 'bulletList') {
          const bulletMatch = rest.match(/^[-*+]\s+(?!\[[ xX]\]\s)/)
          if (bulletMatch) {
            changes.push({ from: insertAt, to: insertAt + bulletMatch[0].length, insert: '' })
          } else {
            const otherMatch = rest.match(/^(?:[-*+]\s+\[[ xX]\]|\d+[.)])\s+/)
            changes.push({
              from: insertAt,
              to: insertAt + (otherMatch ? otherMatch[0].length : 0),
              insert: '- ',
            })
          }
        } else {
          const orderedMatch = rest.match(/^\d+[.)]\s+/)
          if (orderedMatch) {
            changes.push({ from: insertAt, to: insertAt + orderedMatch[0].length, insert: '' })
          } else {
            const otherMatch = rest.match(/^[-*+]\s+(?:\[[ xX]\]\s+)?/)
            changes.push({
              from: insertAt,
              to: insertAt + (otherMatch ? otherMatch[0].length : 0),
              insert: `${orderIndex}. `,
            })
            orderIndex += 1
          }
        }
      }
    }

    if (!changes.length) return false
    dispatch(state.update({ changes, scrollIntoView: true }))
    return true
  }
}

export const insertMarkdownLink: StateCommand = ({ state, dispatch }) => {
  const { from, to } = state.selection.main
  const selected = state.doc.sliceString(from, to)
  const isUrl = /^https?:\/\/\S+$/i.test(selected)
  if (isUrl) {
    const insert = `[link](${selected})`
    dispatch(state.update({
      changes: { from, to, insert },
      selection: EditorSelection.range(from + 1, from + 5),
      scrollIntoView: true,
    }))
    return true
  }
  const label = selected || 'link'
  const insert = `[${label}](https://)`
  const urlStart = from + label.length + 3
  dispatch(state.update({
    changes: { from, to, insert },
    selection: EditorSelection.range(urlStart, urlStart + 'https://'.length),
    scrollIntoView: true,
  }))
  return true
}

export const insertCodeBlock: StateCommand = ({ state, dispatch }) => {
  const { from, to } = state.selection.main
  const selected = state.doc.sliceString(from, to)
  const line = state.doc.lineAt(from)
  const needsLeadingNewline = from > line.from
  const prefix = needsLeadingNewline ? '\n```' : '```'
  const body = selected || ''
  const insert = `${prefix}\n${body}\n\`\`\`\n`
  const cursor = from + prefix.length
  dispatch(state.update({
    changes: { from, to, insert },
    selection: EditorSelection.cursor(cursor),
    scrollIntoView: true,
  }))
  return true
}

export const insertHorizontalRule: StateCommand = ({ state, dispatch }) => {
  const { from, to } = state.selection.main
  const line = state.doc.lineAt(from)
  const prefix = line.text.trim() ? '\n\n' : ''
  const insert = `${prefix}---\n\n`
  dispatch(state.update({
    changes: { from, to, insert },
    selection: EditorSelection.cursor(from + insert.length),
    scrollIntoView: true,
  }))
  return true
}

export const insertMarkdownTable: StateCommand = ({ state, dispatch }) => {
  const { from, to } = state.selection.main
  const line = state.doc.lineAt(from)
  const prefix = line.text.trim() ? '\n\n' : ''
  const table = '| Column 1 | Column 2 |\n| --- | --- |\n| Cell 1 | Cell 2 |\n'
  const insert = `${prefix}${table}`
  const firstHeaderStart = from + prefix.length + 2
  dispatch(state.update({
    changes: { from, to, insert },
    selection: EditorSelection.range(firstHeaderStart, firstHeaderStart + 'Column 1'.length),
    scrollIntoView: true,
  }))
  return true
}

export const continueMarkdownListOrQuote: StateCommand = ({ state, dispatch }) => {
  if (state.selection.ranges.length !== 1 || !state.selection.main.empty) return false
  const pos = state.selection.main.head
  const line = state.doc.lineAt(pos)
  const beforeCursor = line.text.slice(0, pos - line.from)

  const taskMatch = beforeCursor.match(/^(\s*)([-*+])\s+\[[ xX]\]\s+(.*)$/)
  if (taskMatch) {
    if (!taskMatch[3] && pos === line.to) {
      dispatch(state.update({
        changes: { from: line.from, to: line.to, insert: '' },
        selection: EditorSelection.cursor(line.from),
        scrollIntoView: true,
      }))
      return true
    }
    const next = `\n${taskMatch[1]}${taskMatch[2]} [ ] `
    dispatch(state.update({
      changes: { from: pos, to: pos, insert: next },
      selection: EditorSelection.cursor(pos + next.length),
      scrollIntoView: true,
    }))
    return true
  }

  const bulletMatch = beforeCursor.match(/^(\s*)([-*+])\s+(.*)$/)
  if (bulletMatch) {
    if (!bulletMatch[3] && pos === line.to) {
      dispatch(state.update({
        changes: { from: line.from, to: line.to, insert: '' },
        selection: EditorSelection.cursor(line.from),
        scrollIntoView: true,
      }))
      return true
    }
    const next = `\n${bulletMatch[1]}${bulletMatch[2]} `
    dispatch(state.update({
      changes: { from: pos, to: pos, insert: next },
      selection: EditorSelection.cursor(pos + next.length),
      scrollIntoView: true,
    }))
    return true
  }

  const orderedMatch = beforeCursor.match(/^(\s*)(\d+)([.)])\s+(.*)$/)
  if (orderedMatch) {
    if (!orderedMatch[4] && pos === line.to) {
      dispatch(state.update({
        changes: { from: line.from, to: line.to, insert: '' },
        selection: EditorSelection.cursor(line.from),
        scrollIntoView: true,
      }))
      return true
    }
    const nextNum = Number(orderedMatch[2]) + 1
    const next = `\n${orderedMatch[1]}${nextNum}${orderedMatch[3]} `
    dispatch(state.update({
      changes: { from: pos, to: pos, insert: next },
      selection: EditorSelection.cursor(pos + next.length),
      scrollIntoView: true,
    }))
    return true
  }

  const quoteMatch = beforeCursor.match(/^(\s*>+\s?)(.*)$/)
  if (quoteMatch) {
    if (!quoteMatch[2] && pos === line.to) {
      dispatch(state.update({
        changes: { from: line.from, to: line.to, insert: '' },
        selection: EditorSelection.cursor(line.from),
        scrollIntoView: true,
      }))
      return true
    }
    const next = `\n${quoteMatch[1]}`
    dispatch(state.update({
      changes: { from: pos, to: pos, insert: next },
      selection: EditorSelection.cursor(pos + next.length),
      scrollIntoView: true,
    }))
    return true
  }

  return false
}

export function commandForFormatAction(action: MarkdownFormatAction): StateCommand {
  switch (action) {
    case 'h1': return toggleHeadingLevel(1)
    case 'h2': return toggleHeadingLevel(2)
    case 'h3': return toggleHeadingLevel(3)
    case 'bold': return toggleInlineWrap('**')
    case 'italic': return toggleInlineWrap('*')
    case 'strike': return toggleInlineWrap('~~')
    case 'code': return toggleInlineWrap('`')
    case 'codeBlock': return insertCodeBlock
    case 'quote': return toggleLinePrefix('quote')
    case 'bulletList': return toggleLinePrefix('bulletList')
    case 'orderedList': return toggleLinePrefix('orderedList')
    case 'taskList': return toggleLinePrefix('taskList')
    case 'link': return insertMarkdownLink
    case 'table': return insertMarkdownTable
    case 'hr': return insertHorizontalRule
  }
}

export function createMarkdownKeymap(onSave?: () => void): KeyBinding[] {
  const bindings: KeyBinding[] = [
    { key: 'Mod-b', run: toggleInlineWrap('**'), preventDefault: true },
    { key: 'Mod-i', run: toggleInlineWrap('*'), preventDefault: true },
    { key: 'Mod-e', run: toggleInlineWrap('`'), preventDefault: true },
    { key: 'Mod-Shift-x', run: toggleInlineWrap('~~'), preventDefault: true },
    { key: 'Mod-k', run: insertMarkdownLink, preventDefault: true },
    { key: 'Enter', run: continueMarkdownListOrQuote },
  ]
  if (onSave) {
    bindings.push({
      key: 'Mod-s',
      run: () => {
        onSave()
        return true
      },
      preventDefault: true,
    })
  }
  return bindings
}

import { EditorSelection, EditorState } from '@codemirror/state'
import { describe, expect, it } from 'vitest'
import {
  continueMarkdownListOrQuote,
  insertCodeBlock,
  insertHorizontalRule,
  insertMarkdownLink,
  insertMarkdownTable,
  toggleHeadingLevel,
  toggleInlineWrap,
  toggleLinePrefix,
} from './markdownCommands'

function runCommand(
  doc: string,
  selection: { anchor: number; head?: number },
  command: Parameters<typeof EditorState.create>[0] extends never ? never : (target: { state: EditorState; dispatch: (tr: ReturnType<EditorState['update']>) => void }) => boolean,
) {
  let state = EditorState.create({
    doc,
    selection: EditorSelection.single(selection.anchor, selection.head ?? selection.anchor),
  })
  const handled = command({
    state,
    dispatch(tr) {
      state = tr.state
    },
  })
  return { handled, doc: state.doc.toString(), selection: state.selection.main }
}

describe('markdownCommands', () => {
  it('wraps and unwraps inline formatting cleanly', () => {
    const wrapped = runCommand('hello world', { anchor: 6, head: 11 }, toggleInlineWrap('**'))
    expect(wrapped.doc).toBe('hello **world**')
    expect(wrapped.selection.from).toBe(8)
    expect(wrapped.selection.to).toBe(13)

    const unwrapped = runCommand(wrapped.doc, { anchor: 8, head: 13 }, toggleInlineWrap('**'))
    expect(unwrapped.doc).toBe('hello world')
    expect(unwrapped.selection.from).toBe(6)
    expect(unwrapped.selection.to).toBe(11)

    const empty = runCommand('abc', { anchor: 3 }, toggleInlineWrap('`'))
    expect(empty.doc).toBe('abc``')
    expect(empty.selection.head).toBe(4)
  })

  it('toggles and switches heading levels', () => {
    const h1 = runCommand('Title', { anchor: 2 }, toggleHeadingLevel(1))
    expect(h1.doc).toBe('# Title')

    const h2 = runCommand(h1.doc, { anchor: 4 }, toggleHeadingLevel(2))
    expect(h2.doc).toBe('## Title')

    const cleared = runCommand(h2.doc, { anchor: 4 }, toggleHeadingLevel(2))
    expect(cleared.doc).toBe('Title')
  })

  it('toggles quotes, bullet lists, ordered lists, and task lists', () => {
    const quoted = runCommand('line 1\nline 2', { anchor: 0, head: 13 }, toggleLinePrefix('quote'))
    expect(quoted.doc).toBe('> line 1\n> line 2')

    const tasks = runCommand('- alpha\n- beta', { anchor: 0, head: 14 }, toggleLinePrefix('taskList'))
    expect(tasks.doc).toBe('- [ ] alpha\n- [ ] beta')

    const ordered = runCommand(tasks.doc, { anchor: 0, head: tasks.doc.length }, toggleLinePrefix('orderedList'))
    expect(ordered.doc).toBe('1. alpha\n2. beta')

    const bullets = runCommand(ordered.doc, { anchor: 0, head: ordered.doc.length }, toggleLinePrefix('bulletList'))
    expect(bullets.doc).toBe('- alpha\n- beta')
  })

  it('continues and exits lists and blockquotes on Enter', () => {
    const nextBullet = runCommand('- item', { anchor: 6 }, continueMarkdownListOrQuote)
    expect(nextBullet.handled).toBe(true)
    expect(nextBullet.doc).toBe('- item\n- ')

    const exitBullet = runCommand('- ', { anchor: 2 }, continueMarkdownListOrQuote)
    expect(exitBullet.handled).toBe(true)
    expect(exitBullet.doc).toBe('')

    const nextOrdered = runCommand('2. second', { anchor: 9 }, continueMarkdownListOrQuote)
    expect(nextOrdered.doc).toBe('2. second\n3. ')

    const nextTask = runCommand('- [x] done', { anchor: 10 }, continueMarkdownListOrQuote)
    expect(nextTask.doc).toBe('- [x] done\n- [ ] ')

    const nextQuote = runCommand('> note', { anchor: 6 }, continueMarkdownListOrQuote)
    expect(nextQuote.doc).toBe('> note\n> ')
  })

  it('inserts links, code blocks, tables, and horizontal rules', () => {
    const fromLabel = runCommand('docs', { anchor: 0, head: 4 }, insertMarkdownLink)
    expect(fromLabel.doc).toBe('[docs](https://)')

    const fromUrl = runCommand('https://example.com', { anchor: 0, head: 19 }, insertMarkdownLink)
    expect(fromUrl.doc).toBe('[link](https://example.com)')

    const code = runCommand('const x = 1', { anchor: 0, head: 11 }, insertCodeBlock)
    expect(code.doc).toBe('```\nconst x = 1\n```\n')

    const table = runCommand('', { anchor: 0 }, insertMarkdownTable)
    expect(table.doc).toContain('| Column 1 | Column 2 |')

    const hr = runCommand('above', { anchor: 5 }, insertHorizontalRule)
    expect(hr.doc).toBe('above\n\n---\n\n')
  })
})

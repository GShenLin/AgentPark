import { markdown } from '@codemirror/lang-markdown'
import { EditorSelection, EditorState } from '@codemirror/state'
import { GFM } from '@lezer/markdown'
import { describe, expect, it } from 'vitest'
import { buildLivePreviewDecorations, markdownContextFacet } from './livePreviewPlugin'

function collectDecorations(doc: string, cursorPos: number) {
  const state = EditorState.create({
    doc,
    selection: EditorSelection.cursor(cursorPos),
    extensions: [
      markdown({ extensions: [GFM] }),
      markdownContextFacet.of({ documentPath: 'C:/Project/AgentPark/docs/ACKNOWLEDGMENTS.md' }),
    ],
  })
  const set = buildLivePreviewDecorations(state)
  const items: Array<{ from: number; to: number; spec: Record<string, unknown> }> = []
  set.between(0, state.doc.length, (from, to, value) => {
    items.push({ from, to, spec: value.spec as Record<string, unknown> })
  })
  return items
}

describe('livePreviewPlugin', () => {
  it('hides heading syntax on inactive lines and reveals it on the active line', () => {
    const doc = '# Title\n\nParagraph text'
    const inactive = collectDecorations(doc, doc.length)
    expect(inactive.some(item => item.from === 0 && item.to === 2 && !item.spec.class)).toBe(true)
    expect(inactive.some(item => item.from === 0 && item.spec.class === 'cm-md-heading cm-md-h1')).toBe(true)

    const active = collectDecorations(doc, 3)
    expect(active.some(item => item.from === 0 && item.to === 2 && !item.spec.class)).toBe(false)
    expect(active.some(item => item.from === 0 && item.spec.class === 'cm-md-heading cm-md-h1')).toBe(true)
  })

  it('hides inline emphasis marks when cursor is outside and reveals them when cursor enters', () => {
    const doc = 'Hello **world** end'
    const outside = collectDecorations(doc, doc.length)
    expect(outside.some(item => item.from === 6 && item.to === 8)).toBe(true)
    expect(outside.some(item => item.from === 13 && item.to === 15)).toBe(true)

    const inside = collectDecorations(doc, 10)
    expect(inside.some(item => item.from === 6 && item.to === 8 && !item.spec.class)).toBe(false)
    expect(inside.some(item => item.from === 13 && item.to === 15 && !item.spec.class)).toBe(false)
  })

  it('renders task checkboxes and marks completed tasks', () => {
    const doc = '- [x] Done item\n- [ ] Todo item\n\nFooter'
    const items = collectDecorations(doc, doc.length)
    expect(items.some(item => item.spec.class === 'cm-md-task-done')).toBe(true)
    expect(items.filter(item => item.spec.widget && item.spec.widget.constructor.name === 'TaskCheckboxWidget')).toHaveLength(2)
  })

  it('handles nested bold inside links without overlapping decoration errors', () => {
    const doc = '[**English**](ACKNOWLEDGMENTS.md)\n\nBottom'
    const items = collectDecorations(doc, doc.length)
    expect(items.some(item => item.spec.class === 'cm-md-link')).toBe(true)
    expect(items.some(item => item.spec.class === 'cm-md-strong')).toBe(true)
  })

  it('replaces inactive tables and HTML picture blocks with widgets and reveals them when active', () => {
    const doc = [
      '<p align="center">',
      '  <img src="assets/hero.png" alt="Hero" />',
      '</p>',
      '',
      '| A | B |',
      '| --- | --- |',
      '| 1 | 2 |',
      '',
      'Tail',
    ].join('\n')

    const inactive = collectDecorations(doc, doc.length)
    const widgets = inactive.filter(item => item.spec.widget && item.spec.widget.constructor.name === 'RenderedBlockWidget')
    expect(widgets).toHaveLength(2)

    const insideTable = collectDecorations(doc, doc.indexOf('| 1 |'))
    const tableWidgets = insideTable.filter(item => item.spec.widget && item.spec.widget.constructor.name === 'RenderedBlockWidget')
    expect(tableWidgets).toHaveLength(1)
  })

  it('renders inline math outside code blocks and skips math inside fenced code', () => {
    const doc = 'Inline $a + b$ math\n\n```tex\n$not_math$\n```\n\nEnd'
    const items = collectDecorations(doc, doc.length)
    const mathWidgets = items.filter(item => item.spec.widget && item.spec.widget.constructor.name === 'MathWidget')
    expect(mathWidgets).toHaveLength(1)
    expect(items.some(item => item.spec.widget && item.spec.widget.constructor.name === 'CodeFenceBadgeWidget')).toBe(true)
  })
})

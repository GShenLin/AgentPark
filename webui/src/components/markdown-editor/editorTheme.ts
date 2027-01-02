import { HighlightStyle, syntaxHighlighting } from '@codemirror/language'
import type { Extension } from '@codemirror/state'
import { EditorView } from '@codemirror/view'
import { tags } from '@lezer/highlight'

const markdownHighlightStyle = HighlightStyle.define([
  { tag: tags.heading, fontWeight: '700', color: 'var(--text-primary)' },
  { tag: tags.strong, fontWeight: '700' },
  { tag: tags.emphasis, fontStyle: 'italic' },
  { tag: tags.strikethrough, textDecoration: 'line-through', opacity: '0.72' },
  { tag: tags.link, color: 'var(--text-accent, var(--accent-blue))' },
  { tag: tags.url, color: 'var(--text-tertiary)' },
  { tag: tags.monospace, fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace' },
  { tag: [tags.processingInstruction, tags.meta, tags.punctuation], color: 'var(--text-tertiary)' },
  { tag: tags.quote, color: 'var(--text-secondary)' },
  { tag: tags.comment, color: 'var(--text-tertiary)', fontStyle: 'italic' },
  { tag: tags.keyword, color: 'var(--text-accent, var(--accent-blue))' },
  { tag: tags.string, color: 'var(--accent-green)' },
  { tag: tags.number, color: 'var(--accent-amber)' },
])

export const markdownEditorTheme: Extension = [
  syntaxHighlighting(markdownHighlightStyle),
  EditorView.theme({
    '&': {
      height: '100%',
      color: 'var(--ui-dialog-text, var(--text-primary))',
      backgroundColor: 'transparent',
      fontSize: '14.5px',
      fontFamily: 'inherit',
    },
    '&.cm-focused': {
      outline: 'none',
    },
    '.cm-scroller': {
      overflow: 'auto',
      fontFamily: 'inherit',
      lineHeight: '1.72',
    },
    '.cm-content': {
      maxWidth: '860px',
      margin: '0 auto',
      padding: '20px clamp(16px, 3vw, 36px) 56px',
      caretColor: 'var(--accent-blue, #3b82f6)',
    },
    '&.cm-md-mode-source .cm-content': {
      maxWidth: 'none',
      margin: '0',
      padding: '14px 18px 48px',
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
      fontSize: '13.5px',
      lineHeight: '1.65',
    },
    '.cm-gutters': {
      backgroundColor: 'transparent',
      color: 'var(--text-tertiary)',
      borderRight: '1px solid var(--border-subtle)',
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
      fontSize: '12px',
    },
    '.cm-activeLineGutter': {
      backgroundColor: 'color-mix(in srgb, var(--bg-hover) 55%, transparent)',
      color: 'var(--text-primary)',
    },
    '.cm-activeLine': {
      backgroundColor: 'color-mix(in srgb, var(--text-primary) 3.5%, transparent)',
      borderRadius: '4px',
    },
    '.cm-selectionBackground, &.cm-focused .cm-selectionBackground': {
      backgroundColor: 'color-mix(in srgb, var(--accent-blue, #3b82f6) 24%, transparent)',
    },
    '.cm-cursor': {
      borderLeftColor: 'var(--accent-blue, #3b82f6)',
      borderLeftWidth: '2px',
    },
    '.cm-line': {
      padding: '1px 2px',
    },
    '.cm-md-heading': {
      fontWeight: '700',
      letterSpacing: '-0.015em',
      lineHeight: '1.35',
    },
    '.cm-md-h1': {
      fontSize: '1.78em',
      paddingTop: '14px',
      paddingBottom: '6px',
      borderBottom: '1px solid var(--border-subtle)',
      marginBottom: '6px',
    },
    '.cm-md-h2': {
      fontSize: '1.42em',
      paddingTop: '12px',
      paddingBottom: '4px',
      borderBottom: '1px solid color-mix(in srgb, var(--border-subtle) 65%, transparent)',
    },
    '.cm-md-h3': { fontSize: '1.2em', paddingTop: '8px' },
    '.cm-md-h4': { fontSize: '1.08em', paddingTop: '6px' },
    '.cm-md-h5': { fontSize: '1em', paddingTop: '4px' },
    '.cm-md-h6': { fontSize: '0.94em', color: 'var(--text-secondary)', paddingTop: '4px' },
    '.cm-md-strong': { fontWeight: '700' },
    '.cm-md-em': { fontStyle: 'italic' },
    '.cm-md-strike': { textDecoration: 'line-through', opacity: '0.72' },
    '.cm-md-inline-code': {
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
      fontSize: '0.88em',
      padding: '1px 5px',
      borderRadius: '5px',
      backgroundColor: 'color-mix(in srgb, var(--bg-tertiary) 62%, transparent)',
      border: '1px solid color-mix(in srgb, var(--border-subtle) 90%, transparent)',
    },
    '.cm-md-link': {
      color: 'var(--text-accent, var(--accent-blue))',
      textDecoration: 'underline',
      textDecorationColor: 'color-mix(in srgb, var(--text-accent, var(--accent-blue)) 45%, transparent)',
      textUnderlineOffset: '2px',
      cursor: 'pointer',
    },
    '.cm-md-blockquote': {
      borderLeft: '3px solid color-mix(in srgb, var(--accent-blue, #3b82f6) 65%, transparent)',
      paddingLeft: '14px',
      color: 'var(--text-secondary)',
      backgroundColor: 'color-mix(in srgb, var(--bg-secondary) 45%, transparent)',
    },
    '.cm-md-callout-tip': { borderLeftColor: 'var(--accent-green)' },
    '.cm-md-callout-warning': { borderLeftColor: 'var(--accent-amber)' },
    '.cm-md-callout-caution': { borderLeftColor: 'var(--accent-red)' },
    '.cm-md-callout-important': { borderLeftColor: '#a855f7' },
    '.cm-md-bullet': {
      display: 'inline-block',
      width: '6px',
      height: '6px',
      borderRadius: '999px',
      backgroundColor: 'var(--text-secondary)',
      verticalAlign: 'middle',
      marginRight: '4px',
      marginLeft: '4px',
    },
    '.cm-md-task-wrap': {
      display: 'inline-flex',
      alignItems: 'center',
      verticalAlign: 'middle',
      marginRight: '6px',
    },
    '.cm-md-task-checkbox': {
      width: '15px',
      height: '15px',
      margin: '0',
      accentColor: 'var(--accent-blue, #3b82f6)',
      cursor: 'pointer',
    },
    '.cm-md-task-done': {
      color: 'var(--text-tertiary)',
      textDecoration: 'line-through',
    },
    '.cm-md-hr': {
      height: '1px',
      margin: '12px 0',
      backgroundColor: 'var(--border-medium)',
    },
    '.cm-md-code-line': {
      fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
      fontSize: '0.88em',
      lineHeight: '1.6',
      paddingLeft: '14px',
      paddingRight: '14px',
      backgroundColor: 'color-mix(in srgb, var(--bg-secondary) 78%, transparent)',
    },
    '.cm-md-code-first': {
      borderTopLeftRadius: '8px',
      borderTopRightRadius: '8px',
      paddingTop: '8px',
    },
    '.cm-md-code-last': {
      borderBottomLeftRadius: '8px',
      borderBottomRightRadius: '8px',
      paddingBottom: '8px',
    },
    '.cm-md-code-fence-collapsed': {
      minHeight: '10px',
    },
    '.cm-md-code-lang': {
      display: 'inline-block',
      padding: '1px 7px',
      borderRadius: '999px',
      fontSize: '11px',
      fontWeight: '600',
      letterSpacing: '0.02em',
      textTransform: 'uppercase',
      color: 'var(--text-secondary)',
      backgroundColor: 'color-mix(in srgb, var(--bg-tertiary) 75%, transparent)',
    },
    '.cm-md-image-inline, .cm-md-image-block': {
      display: 'inline-block',
      maxWidth: '100%',
      margin: '6px 0',
    },
    '.cm-md-image-block': {
      display: 'block',
    },
    '.cm-md-image': {
      maxWidth: '100%',
      maxHeight: '480px',
      borderRadius: '8px',
      border: '1px solid var(--border-subtle)',
      objectFit: 'contain',
      cursor: 'pointer',
    },
    '.cm-md-table-widget, .cm-md-html-widget': {
      margin: '8px 0',
      padding: '4px 0',
      borderRadius: '8px',
      cursor: 'text',
      overflowX: 'auto',
    },
    '.cm-md-table-widget:hover, .cm-md-html-widget:hover': {
      outline: '1px dashed var(--border-medium)',
      outlineOffset: '4px',
    },
    '.cm-md-table-widget table': {
      width: '100%',
      borderCollapse: 'collapse',
      fontSize: '0.94em',
    },
    '.cm-md-table-widget th, .cm-md-table-widget td': {
      padding: '7px 11px',
      border: '1px solid var(--border-light)',
      textAlign: 'left',
    },
    '.cm-md-table-widget th': {
      fontWeight: '600',
      backgroundColor: 'color-mix(in srgb, var(--bg-secondary) 75%, transparent)',
    },
    '.cm-md-html-widget img': {
      maxWidth: '100%',
      borderRadius: '8px',
    },
    '.cm-md-html-widget a': {
      color: 'var(--text-accent, var(--accent-blue))',
    },
    '.cm-md-math-block': {
      margin: '10px 0',
      padding: '6px 8px',
      overflowX: 'auto',
      textAlign: 'center',
      borderRadius: '6px',
      cursor: 'text',
    },
    '.cm-md-math-block:hover': {
      backgroundColor: 'color-mix(in srgb, var(--bg-hover) 45%, transparent)',
    },
    '.cm-md-math-inline': {
      display: 'inline-block',
      verticalAlign: 'middle',
    },
    '.cm-md-target-line': {
      backgroundColor: 'color-mix(in srgb, var(--accent-blue, #3b82f6) 20%, transparent)',
      boxShadow: 'inset 3px 0 var(--accent-blue, #3b82f6)',
    },
    '.cm-panels': {
      backgroundColor: 'var(--bg-secondary)',
      color: 'var(--text-primary)',
      borderColor: 'var(--border-subtle)',
    },
    '.cm-searchMatch': {
      backgroundColor: 'color-mix(in srgb, var(--accent-amber) 35%, transparent)',
      borderRadius: '2px',
    },
    '.cm-searchMatch-selected': {
      backgroundColor: 'color-mix(in srgb, var(--accent-blue) 40%, transparent)',
    },
  }),
]

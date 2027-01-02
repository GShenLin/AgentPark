<script setup lang="ts">
import { defaultKeymap, history, historyKeymap, indentWithTab, redo, undo } from '@codemirror/commands'
import { markdown } from '@codemirror/lang-markdown'
import { search, searchKeymap } from '@codemirror/search'
import { Compartment, EditorState, Range } from '@codemirror/state'
import { Decoration, EditorView, drawSelection, dropCursor, highlightActiveLine, highlightActiveLineGutter, keymap, lineNumbers } from '@codemirror/view'
import { GFM } from '@lezer/markdown'
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { FileReadContext } from '../../api'
import { t } from '../../i18n'
import type { SourceLocation } from '../memoryFileLinks'
import { markdownEditorTheme } from './editorTheme'
import { createLivePreviewExtension, markdownContextFacet } from './livePreviewPlugin'
import { commandForFormatAction, createMarkdownKeymap } from './markdownCommands'
import type { MarkdownFormatAction } from './types'

const props = withDefaults(defineProps<{
  modelValue: string
  mode: 'live' | 'source'
  documentPath?: string
  fileContext?: FileReadContext | null
  readOnly?: boolean
  highlightLine?: SourceLocation
}>(), {
  documentPath: '',
  fileContext: null,
  readOnly: false,
  highlightLine: undefined,
})

const emit = defineEmits<{
  'update:modelValue': [value: string]
  save: []
  openLink: [href: string]
  previewImage: [payload: { src: string; alt: string }]
}>()

const hostRef = ref<HTMLElement | null>(null)
let view: EditorView | null = null
let syncingExternal = false

const modeCompartment = new Compartment()
const contextCompartment = new Compartment()
const readOnlyCompartment = new Compartment()
const targetLineCompartment = new Compartment()

function buildModeExtension(mode: 'live' | 'source') {
  if (mode === 'live') {
    return [
      EditorView.editorAttributes.of({ class: 'cm-md-mode-live' }),
      createLivePreviewExtension(),
    ]
  }
  return [
    EditorView.editorAttributes.of({ class: 'cm-md-mode-source' }),
    lineNumbers(),
    highlightActiveLineGutter(),
  ]
}

function buildContextExtension() {
  return markdownContextFacet.of({
    documentPath: props.documentPath || undefined,
    context: props.fileContext ?? null,
  })
}

function buildReadOnlyExtension(readOnly: boolean) {
  return [
    EditorState.readOnly.of(readOnly),
    EditorView.editable.of(!readOnly),
  ]
}

function buildTargetLineExtension(stateDocLines: number, docLineFn: (line: number) => { from: number }, location?: SourceLocation) {
  if (!location || location.line < 1 || location.line > stateDocLines) return []
  const endLine = Math.min(stateDocLines, location.endLine ?? location.line)
  const ranges: Range<Decoration>[] = []
  for (let lineNo = location.line; lineNo <= endLine; lineNo += 1) {
    ranges.push(Decoration.line({ class: 'cm-md-target-line' }).range(docLineFn(lineNo).from))
  }
  return EditorView.decorations.of(Decoration.set(ranges))
}

function applyHighlightLine(scrollIntoView: boolean) {
  if (!view) return
  const location = props.highlightLine
  const doc = view.state.doc
  const ext = buildTargetLineExtension(doc.lines, lineNo => doc.line(lineNo), location)
  const effects = [targetLineCompartment.reconfigure(ext)]
  if (scrollIntoView && location && location.line >= 1 && location.line <= doc.lines) {
    const target = doc.line(location.line)
    view.dispatch({
      effects: [...effects, EditorView.scrollIntoView(target.from, { y: 'center' })],
    })
  } else {
    view.dispatch({ effects })
  }
}

function createDomEventHandlers() {
  return EditorView.domEventHandlers({
    click(event) {
      const target = event.target as HTMLElement | null
      if (!target) return false

      const img = target.closest('img') as HTMLImageElement | null
      if (img && (event.ctrlKey || event.metaKey)) {
        event.preventDefault()
        emit('previewImage', { src: img.currentSrc || img.src, alt: img.alt || '' })
        return true
      }

      if (event.ctrlKey || event.metaKey) {
        const mdLink = target.closest('[data-md-href]') as HTMLElement | null
        const href = mdLink?.getAttribute('data-md-href')
          || (target.closest('a') as HTMLAnchorElement | null)?.getAttribute('href')
        if (href) {
          event.preventDefault()
          emit('openLink', href)
          return true
        }
      }
      return false
    },
    dblclick(event) {
      const target = event.target as HTMLElement | null
      const img = target?.closest('img') as HTMLImageElement | null
      if (!img) return false
      event.preventDefault()
      emit('previewImage', { src: img.currentSrc || img.src, alt: img.alt || '' })
      return true
    },
  })
}

onMounted(() => {
  if (!hostRef.value) return
  const state = EditorState.create({
    doc: props.modelValue,
    extensions: [
      EditorView.contentAttributes.of({
        'aria-label': t('memory.file.editorAria'),
        spellcheck: 'false',
      }),
      markdown({ extensions: [GFM] }),
      history(),
      drawSelection(),
      dropCursor(),
      highlightActiveLine(),
      EditorView.lineWrapping,
      search({ top: true }),
      markdownEditorTheme,
      keymap.of([
        ...createMarkdownKeymap(() => emit('save')),
        ...searchKeymap,
        ...historyKeymap,
        ...defaultKeymap,
        indentWithTab,
      ]),
      modeCompartment.of(buildModeExtension(props.mode)),
      contextCompartment.of(buildContextExtension()),
      readOnlyCompartment.of(buildReadOnlyExtension(props.readOnly)),
      targetLineCompartment.of([]),
      createDomEventHandlers(),
      EditorView.updateListener.of(update => {
        if (!update.docChanged || syncingExternal) return
        emit('update:modelValue', update.state.doc.toString())
      }),
    ],
  })

  view = new EditorView({
    state,
    parent: hostRef.value,
  })
  if (props.highlightLine) applyHighlightLine(true)
})

onBeforeUnmount(() => {
  view?.destroy()
  view = null
})

watch(() => props.modelValue, next => {
  if (!view) return
  const current = view.state.doc.toString()
  if (next === current) return
  syncingExternal = true
  try {
    view.dispatch({
      changes: { from: 0, to: current.length, insert: next },
    })
  } finally {
    syncingExternal = false
  }
  if (props.highlightLine) applyHighlightLine(false)
})

watch(() => props.mode, next => {
  if (!view) return
  view.dispatch({
    effects: modeCompartment.reconfigure(buildModeExtension(next)),
  })
})

watch(() => [props.documentPath, props.fileContext?.graphId, props.fileContext?.nodeId], () => {
  if (!view) return
  view.dispatch({
    effects: contextCompartment.reconfigure(buildContextExtension()),
  })
})

watch(() => props.readOnly, next => {
  if (!view) return
  view.dispatch({
    effects: readOnlyCompartment.reconfigure(buildReadOnlyExtension(next)),
  })
})

watch(() => props.highlightLine, () => {
  applyHighlightLine(true)
})

function runFormat(action: MarkdownFormatAction) {
  if (!view || props.readOnly) return
  commandForFormatAction(action)(view)
  view.focus()
}

function focus() {
  view?.focus()
}

function runUndo() {
  if (!view || props.readOnly) return
  undo(view)
  view.focus()
}

function runRedo() {
  if (!view || props.readOnly) return
  redo(view)
  view.focus()
}

defineExpose({
  runFormat,
  focus,
  undo: runUndo,
  redo: runRedo,
})
</script>

<template>
  <div ref="hostRef" class="markdown-editor-host" />
</template>

<style scoped>
.markdown-editor-host {
  display: flex;
  flex: 1;
  min-width: 0;
  min-height: 0;
  width: 100%;
  height: 100%;
  overflow: hidden;
}

.markdown-editor-host :deep(.cm-editor) {
  flex: 1;
  min-width: 0;
  min-height: 0;
  width: 100%;
  height: 100%;
}
</style>

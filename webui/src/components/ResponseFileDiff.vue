<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { t } from '../i18n'
import type { ParsedFilePatch } from '../utils/responseMetadataDiff'
import { memoryFileOperationLabel } from './memoryDetailLabels'

const props = defineProps<{
  patches: ParsedFilePatch[]
  clickableLines?: boolean
  inlineEditable?: boolean
  activeEditLine?: number | null
  lineEdits?: Record<number, string>
}>()

const emit = defineEmits<{
  (event: 'line-click', payload: { path: string; lineNumber: number; text: string }): void
  (event: 'update-line', payload: { lineNumber: number; text: string }): void
  (event: 'finish-line-edit'): void
  (event: 'save-edits'): void
}>()

const activeInputRef = ref<HTMLTextAreaElement | HTMLTextAreaElement[] | null>(null)

function lineNumber(value: number | undefined): string {
  return value === undefined ? '—' : String(value)
}

function isLineInteractive(value: number | undefined): boolean {
  return value !== undefined && (Boolean(props.inlineEditable) || Boolean(props.clickableLines))
}

function isLineActive(value: number | undefined): boolean {
  return Boolean(props.inlineEditable) && value !== undefined && props.activeEditLine === value
}

function hasEditedValue(value: number | undefined): boolean {
  return value !== undefined && props.lineEdits != null && Object.prototype.hasOwnProperty.call(props.lineEdits, value)
}

function displayAfterText(lineNum: number | undefined, fallbackText: string): string {
  if (hasEditedValue(lineNum)) return props.lineEdits![lineNum!]!
  return fallbackText
}

function lineRows(text: string): number {
  return Math.max(1, text.split('\n').length)
}

function hasActiveTextSelection(): boolean {
  if (typeof window === 'undefined' || typeof window.getSelection !== 'function') return false
  const selection = window.getSelection()
  return Boolean(selection && !selection.isCollapsed && selection.toString().length > 0)
}

function handleAfterLineClick(path: string, value: number | undefined, fallbackText: string) {
  if (!isLineInteractive(value) || value === undefined) return
  if (isLineActive(value)) return
  if (hasActiveTextSelection()) return
  emit('line-click', { path, lineNumber: value, text: displayAfterText(value, fallbackText) })
}

function onInlineInput(lineNum: number, event: Event) {
  const target = event.target as HTMLTextAreaElement
  emit('update-line', { lineNumber: lineNum, text: target.value })
}

function onInlineKeydown(lineNum: number, event: KeyboardEvent) {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    event.stopPropagation()
    emit('save-edits')
    return
  }
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    emit('finish-line-edit')
    return
  }
  if (event.key === 'Tab') {
    event.preventDefault()
    const el = event.target as HTMLTextAreaElement
    const start = el.selectionStart
    const end = el.selectionEnd
    const nextValue = `${el.value.slice(0, start)}  ${el.value.slice(end)}`
    emit('update-line', { lineNumber: lineNum, text: nextValue })
    void nextTick(() => {
      el.setSelectionRange(start + 2, start + 2)
    })
  }
}

watch(
  () => props.activeEditLine,
  async (activeLine) => {
    if (activeLine == null) return
    await nextTick()
    const target = Array.isArray(activeInputRef.value) ? activeInputRef.value[0] : activeInputRef.value
    if (target) {
      target.focus()
      const end = target.value.length
      target.setSelectionRange(end, end)
    }
  },
)
</script>

<template>
  <div class="file-diffs">
    <section
      v-for="(patch, patchIndex) in patches"
      :key="`${patch.path}-${patchIndex}`"
      class="file-diff"
      :data-diff-patch-index="patchIndex"
      :data-diff-path="patch.path"
    >
      <header class="diff-header">
        <strong>{{ patch.path }}</strong>
        <span>{{ memoryFileOperationLabel(patch.operation) }}</span>
      </header>
      <div v-if="!patch.hunks.length" class="diff-empty">{{ t('memory.file.noLineChanges') }}</div>
      <section
        v-for="(hunk, hunkIndex) in patch.hunks"
        :key="hunkIndex"
        class="diff-hunk"
        :data-diff-hunk-index="hunkIndex"
      >
        <div class="hunk-title">
          <span>{{ hunk.header || t('memory.file.changedLines') }}</span>
          <small v-if="!hunk.hasLineNumbers">{{ t('memory.file.noLineNumbers') }}</small>
        </div>
        <div class="diff-columns">
          <div class="column-label">{{ t('memory.file.before', { path: patch.path }) }}</div>
          <div class="column-label">{{ t('memory.file.after', { path: patch.path }) }}</div>
        </div>
        <div
          v-for="(row, rowIndex) in hunk.rows"
          :key="rowIndex"
          class="diff-row"
          :data-diff-row-index="rowIndex"
        >
          <div
            data-diff-side="before"
            :class="['diff-cell', row.before?.kind === 'removed' && 'removed', !row.before && 'empty']"
          >
            <span class="line-number">{{ lineNumber(row.before?.lineNumber) }}</span>
            <span class="line-marker">{{ row.before?.kind === 'removed' ? '−' : ' ' }}</span>
            <code>{{ row.before?.text ?? '' }}</code>
          </div>
          <div
            data-diff-side="after"
            :class="[
              'diff-cell',
              row.after?.kind === 'added' && 'added',
              !row.after && 'empty',
              isLineInteractive(row.after?.lineNumber) && 'is-clickable',
              hasEditedValue(row.after?.lineNumber) && 'is-edited',
              isLineActive(row.after?.lineNumber) && 'is-editing',
            ]"
            :title="isLineInteractive(row.after?.lineNumber) && !isLineActive(row.after?.lineNumber) ? t('git.clickLineToEdit') : undefined"
            @click="handleAfterLineClick(patch.path, row.after?.lineNumber, row.after?.text ?? '')"
          >
            <span class="line-number">{{ lineNumber(row.after?.lineNumber) }}</span>
            <span class="line-marker">{{ hasEditedValue(row.after?.lineNumber) ? '✎' : (row.after?.kind === 'added' ? '+' : ' ') }}</span>
            <textarea
              v-if="isLineActive(row.after?.lineNumber) && row.after?.lineNumber !== undefined"
              ref="activeInputRef"
              class="inline-line-editor"
              :value="displayAfterText(row.after.lineNumber, row.after.text)"
              :rows="lineRows(displayAfterText(row.after.lineNumber, row.after.text))"
              spellcheck="false"
              @click.stop
              @input="onInlineInput(row.after.lineNumber, $event)"
              @keydown="onInlineKeydown(row.after.lineNumber, $event)"
              @blur="emit('finish-line-edit')"
            />
            <code v-else>{{ displayAfterText(row.after?.lineNumber, row.after?.text ?? '') }}</code>
          </div>
        </div>
      </section>
    </section>
  </div>
</template>

<style scoped>
.file-diffs,
.file-diff,
.diff-hunk {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.file-diffs {
  font-size: var(--theme-panel-memory-panel-font-diff, 14px);
}

.file-diffs,
.file-diff {
  gap: 8px;
}

.diff-header,
.hunk-title {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  overflow-wrap: anywhere;
}

.diff-header {
  color: var(--text-primary);
  font-size: inherit;
}

.diff-header span,
.hunk-title,
.diff-empty {
  color: var(--text-secondary);
  font-size: inherit;
}

.diff-hunk {
  overflow: auto;
  border: 1px solid var(--border-light);
  border-radius: 7px;
  background: var(--bg-secondary);
}

.hunk-title {
  min-width: 760px;
  padding: 5px 8px;
  border-bottom: 1px solid var(--border-light);
}

.diff-columns,
.diff-row {
  display: grid;
  grid-template-columns: minmax(380px, 1fr) minmax(380px, 1fr);
  min-width: 760px;
}

.column-label {
  padding: 7px 8px;
  border-bottom: 1px solid var(--border-light);
  color: rgba(186, 230, 253, 0.84);
  font-size: inherit;
  font-weight: 700;
}

.column-label + .column-label,
.diff-cell + .diff-cell {
  border-left: 1px solid var(--border-light);
}

.diff-cell {
  display: grid;
  grid-template-columns: 42px 18px minmax(0, 1fr);
  min-height: 24px;
  color: var(--text-secondary);
  font-size: inherit;
  line-height: 24px;
}

.diff-cell.removed {
  background: rgba(127, 29, 29, 0.3);
}

.diff-cell.added {
  background: rgba(20, 83, 45, 0.3);
}

.diff-cell.empty {
  background: var(--bg-secondary);
}

.diff-cell.is-clickable {
  cursor: text;
}

.diff-cell.is-clickable:hover {
  outline: 1px solid color-mix(in srgb, var(--accent-blue) 45%, transparent);
  outline-offset: -1px;
}

.diff-cell.is-edited {
  background: rgba(217, 119, 6, 0.22);
}

.diff-cell.is-editing {
  background: color-mix(in srgb, var(--accent-blue, #3b82f6) 16%, var(--bg-primary));
  outline: 1px solid var(--accent-blue, #3b82f6);
  outline-offset: -1px;
}

.line-number {
  padding-right: 7px;
  color: rgba(100, 116, 139, 0.9);
  text-align: right;
  user-select: none;
}

.line-marker {
  color: var(--text-secondary);
  text-align: center;
  user-select: none;
}

.diff-cell.removed .line-marker {
  color: rgba(252, 165, 165, 0.94);
}

.diff-cell.added .line-marker {
  color: rgba(134, 239, 172, 0.94);
}

.diff-cell.is-edited .line-marker {
  color: #fbbf24;
}

.diff-cell code {
  padding-right: 8px;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
  font: inherit;
}

.inline-line-editor {
  box-sizing: border-box;
  width: 100%;
  min-height: 24px;
  margin: 0;
  padding: 0 8px 0 0;
  border: 0;
  outline: 0;
  resize: none;
  background: transparent;
  color: var(--text-primary);
  font: inherit;
  line-height: 24px;
  overflow: hidden;
  white-space: pre-wrap;
}
</style>

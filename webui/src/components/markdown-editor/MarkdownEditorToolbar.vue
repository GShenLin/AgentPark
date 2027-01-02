<script setup lang="ts">
import { t } from '../../i18n'
import type { MarkdownFormatAction, MarkdownViewMode } from './types'

const props = withDefaults(defineProps<{
  mode: MarkdownViewMode
  dirty: boolean
  saving: boolean
  savedNotice: boolean
  autoSave: boolean
  readOnly?: boolean
}>(), {
  readOnly: false,
})

const emit = defineEmits<{
  'update:mode': [mode: MarkdownViewMode]
  'update:autoSave': [enabled: boolean]
  format: [action: MarkdownFormatAction]
  save: []
  revert: []
}>()

type FormatButton = {
  action: MarkdownFormatAction
  label: string
  titleKey: string
  mono?: boolean
  italic?: boolean
  bold?: boolean
  strike?: boolean
  dividerAfter?: boolean
}

const formatButtons: readonly FormatButton[] = [
  { action: 'h1', label: 'H1', titleKey: 'memory.file.format.h1', bold: true },
  { action: 'h2', label: 'H2', titleKey: 'memory.file.format.h2', bold: true },
  { action: 'h3', label: 'H3', titleKey: 'memory.file.format.h3', bold: true, dividerAfter: true },
  { action: 'bold', label: 'B', titleKey: 'memory.file.format.bold', bold: true },
  { action: 'italic', label: 'I', titleKey: 'memory.file.format.italic', italic: true },
  { action: 'strike', label: 'S', titleKey: 'memory.file.format.strike', strike: true },
  { action: 'code', label: '</>', titleKey: 'memory.file.format.code', mono: true, dividerAfter: true },
  { action: 'quote', label: '❝', titleKey: 'memory.file.format.quote' },
  { action: 'bulletList', label: '•', titleKey: 'memory.file.format.bulletList' },
  { action: 'orderedList', label: '1.', titleKey: 'memory.file.format.orderedList', mono: true },
  { action: 'taskList', label: '☑', titleKey: 'memory.file.format.taskList', dividerAfter: true },
  { action: 'link', label: '⛓', titleKey: 'memory.file.format.link' },
  { action: 'codeBlock', label: '{ }', titleKey: 'memory.file.format.codeBlock', mono: true },
  { action: 'table', label: '⊞', titleKey: 'memory.file.format.table' },
  { action: 'hr', label: '―', titleKey: 'memory.file.format.hr' },
]

const modes: readonly { value: MarkdownViewMode; labelKey: string }[] = [
  { value: 'live', labelKey: 'memory.file.modeLive' },
  { value: 'source', labelKey: 'memory.file.modeSource' },
  { value: 'reading', labelKey: 'memory.file.modeReading' },
]

function onAutoSaveToggle(event: Event) {
  emit('update:autoSave', (event.target as HTMLInputElement).checked)
}
</script>

<template>
  <div class="md-toolbar" role="toolbar" :aria-label="t('memory.file.toolbarLabel')">
    <div v-if="!readOnly && mode !== 'reading'" class="md-toolbar-format">
      <template v-for="btn in formatButtons" :key="btn.action">
        <button
          type="button"
          class="md-fmt-btn"
          :class="{
            'is-bold': btn.bold,
            'is-italic': btn.italic,
            'is-strike': btn.strike,
            'is-mono': btn.mono,
          }"
          :title="t(btn.titleKey)"
          :aria-label="t(btn.titleKey)"
          @mousedown.prevent
          @click="emit('format', btn.action)"
        >
          {{ btn.label }}
        </button>
        <span v-if="btn.dividerAfter" class="md-toolbar-sep" aria-hidden="true" />
      </template>
    </div>

    <div class="md-toolbar-right">
      <div class="md-mode-switch" role="group" :aria-label="t('memory.file.viewModeLabel')">
        <button
          v-for="item in modes"
          :key="item.value"
          type="button"
          class="md-mode-btn"
          :class="{ 'is-active': props.mode === item.value }"
          :aria-pressed="props.mode === item.value"
          @click="emit('update:mode', item.value)"
        >
          {{ t(item.labelKey) }}
        </button>
      </div>

      <template v-if="!readOnly">
        <label class="md-autosave-toggle" :title="t('memory.file.autoSaveHint')">
          <input type="checkbox" :checked="autoSave" @change="onAutoSaveToggle" />
          <span>{{ t('memory.file.autoSave') }}</span>
        </label>

        <span v-if="saving" class="md-save-state is-saving" role="status">{{ t('common.saving') }}</span>
        <span v-else-if="dirty" class="md-save-state is-dirty">{{ t('memory.file.unsaved') }}</span>
        <span v-else-if="savedNotice" class="md-save-state is-saved" role="status">{{ t('memory.file.saved') }}</span>

        <button
          v-if="dirty"
          type="button"
          class="md-action-btn"
          :disabled="saving"
          @click="emit('revert')"
        >
          {{ t('memory.file.revert') }}
        </button>
        <button
          v-if="dirty || saving"
          type="button"
          class="md-action-btn is-primary"
          :disabled="saving || !dirty"
          :title="t('memory.file.saveShortcut')"
          @click="emit('save')"
        >
          {{ t(saving ? 'common.saving' : 'common.save') }}
        </button>
      </template>
    </div>
  </div>
</template>

<style scoped>
.md-toolbar {
  display: flex;
  flex: 0 0 auto;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  padding: 6px 14px;
  border-bottom: 1px solid var(--ui-dialog-divider, var(--border-subtle));
  background: color-mix(in srgb, var(--bg-secondary) 72%, var(--ui-dialog-background, var(--bg-primary)));
}

.md-toolbar-format {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 2px;
  min-width: 0;
}

.md-fmt-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 26px;
  height: 26px;
  padding: 0 6px;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--text-secondary);
  font: inherit;
  font-size: 12px;
  line-height: 1;
  cursor: pointer;
  transition: background 120ms ease, color 120ms ease, border-color 120ms ease;
}

.md-fmt-btn:hover {
  background: var(--bg-hover);
  color: var(--text-primary);
  border-color: var(--border-subtle);
}

.md-fmt-btn.is-bold { font-weight: 700; }
.md-fmt-btn.is-italic { font-style: italic; font-family: Georgia, serif; }
.md-fmt-btn.is-strike { text-decoration: line-through; }
.md-fmt-btn.is-mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 11px; }

.md-toolbar-sep {
  width: 1px;
  height: 14px;
  margin: 0 4px;
  background: var(--border-light);
}

.md-toolbar-right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-inline-start: auto;
}

.md-mode-switch {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--bg-tertiary) 78%, transparent);
}

.md-mode-btn {
  height: 24px;
  padding: 0 9px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--text-secondary);
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  cursor: pointer;
  transition: background 120ms ease, color 120ms ease, box-shadow 120ms ease;
}

.md-mode-btn:hover {
  color: var(--text-primary);
}

.md-mode-btn.is-active {
  background: var(--bg-primary);
  color: var(--text-primary);
  box-shadow: var(--shadow-sm);
}

.md-autosave-toggle {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--text-secondary);
  cursor: pointer;
  user-select: none;
}

.md-autosave-toggle input {
  width: 13px;
  height: 13px;
  margin: 0;
  accent-color: var(--accent-blue, #3b82f6);
  cursor: pointer;
}

.md-save-state {
  font-size: 11.5px;
  font-weight: 500;
  white-space: nowrap;
}

.md-save-state.is-dirty {
  color: var(--accent-amber);
}

.md-save-state.is-saved {
  color: var(--accent-green);
}

.md-save-state.is-saving {
  color: var(--text-secondary);
}

.md-action-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 26px;
  padding: 0 10px;
  border: 1px solid var(--border-light);
  border-radius: 7px;
  background: var(--bg-secondary);
  color: var(--text-primary);
  font: inherit;
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  cursor: pointer;
  transition: background 120ms ease, border-color 120ms ease;
}

.md-action-btn:hover:not(:disabled) {
  background: var(--bg-hover);
  border-color: var(--border-medium);
}

.md-action-btn.is-primary {
  border-color: var(--ui-primary-border, var(--accent-blue));
  background: var(--ui-primary-background, rgba(59, 130, 246, 0.14));
  color: var(--ui-primary-text, var(--accent-blue));
}

.md-action-btn.is-primary:hover:not(:disabled) {
  background: var(--ui-primary-hover-background, rgba(59, 130, 246, 0.24));
}

.md-action-btn:disabled {
  opacity: 0.6;
  cursor: wait;
}
</style>

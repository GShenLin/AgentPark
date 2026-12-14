<script setup lang="ts">
import { onBeforeUnmount, watch } from 'vue'
import { t } from '../i18n'
import type { ParsedFilePatch } from '../utils/responseMetadataDiff'
import DialogCloseButton from './DialogCloseButton.vue'
import ResponseFileDiff from './ResponseFileDiff.vue'

const props = defineProps<{
  open: boolean
  path: string
  patches: ParsedFilePatch[]
}>()

const emit = defineEmits<{
  (event: 'close'): void
}>()

function handleKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && props.open) emit('close')
}

watch(() => props.open, (open) => {
  if (open) window.addEventListener('keydown', handleKeydown)
  else window.removeEventListener('keydown', handleKeydown)
}, { immediate: true })

onBeforeUnmount(() => window.removeEventListener('keydown', handleKeydown))
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="diff-dialog-backdrop" @mousedown.self="emit('close')">
      <section class="diff-dialog" role="dialog" aria-modal="true" :aria-label="t('memory.file.diff')">
        <header class="diff-dialog-head">
          <div class="diff-dialog-title">
            <strong>{{ t('memory.file.diff') }}</strong>
            <span :title="path">{{ path }}</span>
          </div>
          <DialogCloseButton :aria-label="t('memory.file.closeDiff')" @click="emit('close')" />
        </header>
        <div class="diff-dialog-body">
          <ResponseFileDiff :patches="patches" />
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.diff-dialog-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1200;
  box-sizing: border-box;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: max(24px, calc(env(titlebar-area-height, 0px) + 16px)) 24px 24px;
  background: var(--ui-dialog-backdrop);
  backdrop-filter: blur(4px);
}

.diff-dialog {
  display: flex;
  flex-direction: column;
  width: min(1400px, 96vw);
  max-height: 100%;
  overflow: hidden;
  border: 1px solid var(--ui-dialog-border);
  border-radius: var(--ui-dialog-radius);
  background: var(--ui-dialog-background);
  color: var(--ui-dialog-text);
  box-shadow: var(--ui-dialog-shadow);
}

.diff-dialog-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--ui-dialog-divider);
}

.diff-dialog-title {
  display: flex;
  flex-direction: column;
  min-width: 0;
  gap: 3px;
}

.diff-dialog-title strong { font-size: 14px; }
.diff-dialog-title span {
  overflow: hidden;
  color: rgba(148, 163, 184, 0.94);
  font-size: 11px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.diff-dialog-body {
  min-height: 0;
  padding: 12px;
  overflow: auto;
}

@media (prefers-reduced-transparency: reduce) {
  .diff-dialog-backdrop { backdrop-filter: none; }
}

@media (max-width: 700px) {
  .diff-dialog-backdrop { padding: max(8px, calc(env(titlebar-area-height, 0px) + 8px)) 8px 8px; }
  .diff-dialog { width: 100%; max-height: 100%; }
}
</style>

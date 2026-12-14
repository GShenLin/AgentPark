<script setup lang="ts">
import type { ClipboardMessage } from '../messageClipboard'
import { computed } from 'vue'
import { t } from '../i18n'
import type { MessageEnvelope } from '../api'
import ActionButton from '../components/ActionButton.vue'
import DangerButton from '../components/DangerButton.vue'
import { memoryClipboardMessage } from '../components/memoryMessageText'
import { feedRoleClass, memoryRoleLabel } from '../components/memoryFeedTools'
import MobileMessageText from './MobileMessageText.vue'

const props = defineProps<{
  message: MessageEnvelope
}>()

const emit = defineEmits<{
  (event: 'save', text: string): void
  (event: 'copy', message: ClipboardMessage): void
  (event: 'delete', message: MessageEnvelope): void
}>()

function roleKey() {
  return feedRoleClass(String((props.message as any)?.role || 'assistant'))
}

function roleLabel() {
  return memoryRoleLabel(roleKey(), String((props.message as any)?.role || ''))
}

const copyContent = computed(() => memoryClipboardMessage(props.message))
const canCopy = computed(() => !!copyContent.value.text || copyContent.value.attachments.length > 0)

function canDelete() {
  return !!String((props.message as any)?.id || '').trim()
}
</script>

<template>
  <article class="mobile-memory-card" :class="`role-${roleKey()}`">
    <div class="mobile-memory-card-head">
      <span>{{ roleLabel() }}</span>
      <span>{{ String((message as any)?.created_at || '') }}</span>
    </div>
    <div class="mobile-memory-card-body">
      <MobileMessageText :message="message" />
      <div v-if="canCopy || canDelete()" class="mobile-memory-card-actions">
        <ActionButton v-if="copyContent.text" variant="primary" compact @click="emit('save', copyContent.text)">{{ t('common.save') }}</ActionButton>
        <ActionButton v-if="canCopy" compact @click="emit('copy', copyContent)">{{ t('memory.copyText') }}</ActionButton>
        <DangerButton v-if="canDelete()" compact @click="emit('delete', message)">{{ t('common.delete') }}</DangerButton>
      </div>
    </div>
  </article>
</template>

<style scoped>
.mobile-memory-card {
  min-width: 0;
  border: 1px solid var(--border-light);
  border-radius: 8px;
  background: var(--bg-secondary);
  overflow: visible;
}

.mobile-memory-card.role-user { border-left: 4px solid rgba(56, 189, 248, 0.68); }
.mobile-memory-card.role-assistant { border-left: 4px solid rgba(34, 197, 94, 0.68); }
.mobile-memory-card.role-progress { border-left: 4px solid rgba(56, 189, 248, 0.62); }
.mobile-memory-card.role-tool { border-left: 4px solid rgba(244, 114, 182, 0.68); }
.mobile-memory-card.role-metadata { border-left: 4px solid rgba(167, 139, 250, 0.72); background: rgba(76, 29, 149, 0.12); }

.mobile-memory-card-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 9px;
  border-bottom: 1px solid var(--border-light);
  color: var(--text-primary);
  font-size: 11px;
  font-weight: 700;
}

.mobile-memory-card-head span:last-child {
  min-width: 0;
  color: var(--text-secondary);
  font-size: 10px;
  font-weight: 400;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.mobile-memory-card-body { padding: 9px; }

.mobile-memory-card-actions {
  display: flex;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}

</style>

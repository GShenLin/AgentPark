<script setup lang="ts">
import { t } from '../i18n'

defineProps<{
  title: string
  subtitle?: string
  pinned: boolean
  dirty?: boolean
  draggable?: boolean
  closeDisabled?: boolean
}>()

const emit = defineEmits<{
  togglePin: []
  close: []
  dragstart: [event: DragEvent]
}>()
</script>

<template>
  <header
    class="workspace-card-head"
    :class="{ 'is-draggable': draggable }"
    :draggable="draggable"
    @dblclick="!pinned && emit('togglePin')"
    @dragstart="emit('dragstart', $event)"
  >
    <div class="workspace-card-heading">
      <div class="workspace-card-title-row">
        <slot name="icon" />
        <strong class="workspace-card-title" :title="title">{{ title }}</strong>
        <span v-if="!pinned" class="workspace-card-preview-pill">{{ t('workspace.tabs.preview') }}</span>
        <span v-if="dirty" class="workspace-card-dirty-dot" :title="t('workspace.tabs.unsaved')" aria-hidden="true" />
      </div>
      <span v-if="subtitle" class="workspace-card-subtitle" :title="subtitle">{{ subtitle }}</span>
    </div>
    <div class="workspace-card-controls">
      <slot name="actions" />
      <button
        type="button"
        class="workspace-card-btn workspace-card-pin-btn"
        :class="{ 'is-pinned': pinned }"
        draggable="false"
        :aria-pressed="pinned"
        :aria-label="t(pinned ? 'workspace.tabs.unpinNamed' : 'workspace.tabs.pinNamed', { name: title })"
        :title="t(pinned ? 'workspace.tabs.unpin' : 'workspace.tabs.pin')"
        @click.stop="emit('togglePin')"
      >
        <svg viewBox="0 0 16 16" aria-hidden="true">
          <path d="M9.8 2.4 13.6 6.2 12.1 7.7 10.7 6.8 8.3 9.2 9.1 11.6 7.8 12.9 5.5 10.6 2.8 13.3 2.7 13.2 5.4 10.5 3.1 8.2 4.4 6.9 6.8 7.7 9.2 5.3 8.3 3.9z" />
        </svg>
      </button>
      <button
        type="button"
        class="workspace-card-btn workspace-card-close-btn"
        draggable="false"
        :disabled="closeDisabled"
        :aria-label="t('workspace.tabs.closeNamed', { name: title })"
        :title="t('workspace.tabs.close')"
        @click.stop="emit('close')"
      >
        <svg viewBox="0 0 12 12" aria-hidden="true">
          <path d="M2.5 2.5l7 7M9.5 2.5l-7 7" />
        </svg>
      </button>
    </div>
  </header>
</template>

<style scoped src="./workspacePaneCardHeader.css"></style>

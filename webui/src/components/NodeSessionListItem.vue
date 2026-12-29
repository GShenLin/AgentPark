<script setup lang="ts">
import { computed } from 'vue'
import type { NodeSession } from '../nodeSessionsApi'
import ProcessingSpinner from './ProcessingSpinner.vue'

const props = defineProps<{ session: NodeSession; selected: boolean; renamable?: boolean }>()
const emit = defineEmits<{ select: []; rename: []; contextmenu: [event: MouseEvent] }>()
const status = computed(() => props.session.processing ? '正在处理中'
  : props.session.unread_completion_id ? '已落盘未阅读' : '')
const label = computed(() => status.value ? `${props.session.title} · ${status.value}` : props.session.title)

function requestRename(event: MouseEvent | KeyboardEvent) {
  if (!props.renamable) return
  event.preventDefault()
  emit('rename')
}
</script>

<template>
  <li>
    <button type="button" class="session-row" :aria-current="selected ? 'true' : undefined"
      :title="`${label}（${renamable ? '双击或按 F2 重命名；' : ''}上下拖动或按 Alt + ↑ / ↓ 排序）`"
      :aria-keyshortcuts="renamable ? 'F2' : undefined" :aria-label="label" @click="emit('select')"
      @contextmenu.prevent.stop="emit('contextmenu', $event)"
      @dblclick="requestRename" @keydown.f2="requestRename">
      <span class="session-label">{{ session.title }}</span>
      <span class="session-indicator" aria-hidden="true">
        <ProcessingSpinner v-if="session.processing" />
        <span v-else-if="session.unread_completion_id" class="session-unread-dot" />
      </span>
    </button>
  </li>
</template>

<style scoped>
.session-row { display: flex; align-items: center; gap: 6px; width: 100%; min-height: 34px; padding: 6px 7px; text-align: left; border: 1px solid transparent; border-radius: 6px; background: transparent; color: var(--text-primary); font: inherit; font-size: 13px; cursor: pointer; }
.session-row:hover, .session-row[aria-current='true'] { background: var(--bg-primary); }
li[draggable='true'] .session-row { cursor: grab; }
li[draggable='true'] .session-row:active { cursor: grabbing; }
.session-row[aria-current='true'] { border-color: var(--text-accent, #4269c7); }
.session-row:focus-visible { outline: 2px solid var(--text-accent, #4269c7); outline-offset: -2px; }
.session-label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.session-indicator { flex: 0 0 14px; display: grid; place-items: center; color: var(--text-secondary); }
.session-unread-dot { width: 7px; height: 7px; border-radius: 50%; background: #3b82f6; }
</style>

<script setup lang="ts">
import { computed } from 'vue'
import type { NodeSession } from '../nodeSessionsApi'
import ActionButton from './ActionButton.vue'

const props = defineProps<{ group: NodeSession[]; disabled: boolean }>()
const emit = defineEmits<{ add: []; read: [completions: Record<string, string>] }>()
const unread = computed(() => {
  const completions: Record<string, string> = {}
  for (const row of props.group) {
    if (row.group_task && !row.processing && row.unread_completion_id) {
      completions[row.id] = row.unread_completion_id
    }
  }
  return completions
})
const count = computed(() => Object.keys(unread.value).length)
const readLabel = computed(() => `将 ${count.value} 个组任务标为已读`)
</script>

<template>
  <div class="list-actions">
    <ActionButton v-if="count" compact class="read-tasks" :disabled="disabled"
      :title="readLabel" :aria-label="readLabel" @click="emit('read', unread)">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
        stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="m2 12 5 5L17 7M12 16l1 1L23 7" />
      </svg>
      <span>组任务已读</span>
    </ActionButton>
    <ActionButton compact class="new-session" :disabled="disabled" title="新建会话" aria-label="新建会话"
      @click="emit('add')"><span class="plus">＋ </span><span class="label">新建会话</span></ActionButton>
  </div>
</template>

<style scoped>
.list-actions { display: flex; align-items: center; gap: 6px; margin-left: auto; white-space: nowrap; }
.read-tasks { display: inline-flex; align-items: center; justify-content: center; gap: 4px; }
.read-tasks svg { color: var(--text-accent, #3b82f6); }
@container (max-width: 248px) {
  .read-tasks span { display: none; }
  .read-tasks.compact { width: 30px; padding: 0; }
}
@container (max-width: 160px) {
  .list-actions { gap: 4px; }
  .new-session.compact { padding-inline: 6px; }
  .new-session .plus { display: none; }
}
@container (max-width: 132px) {
  .new-session .plus { display: inline; }
  .new-session .label { display: none; }
  .list-actions .action-button.compact { width: 28px; padding: 0; }
}
</style>

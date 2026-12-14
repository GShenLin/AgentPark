<script setup lang="ts">
import { computed } from 'vue'
import { useWorkspaceVoice } from './workspaceVoice'
import { workspacePreferences } from '../workspacePreferences'

const props = defineProps<{ graphId: string; nodeId: string; conversationId?: string; statusOnly?: boolean; disabled?: boolean }>()
const voice = useWorkspaceVoice()
const state = computed(() => voice.status(props.graphId, props.nodeId, props.conversationId))
function click() {
  if (state.value) voice.hangup(props.graphId, props.nodeId, props.conversationId)
  else voice.start(props.graphId, props.nodeId, props.conversationId)
}
</script>

<template>
  <button v-if="state || (!statusOnly && workspacePreferences.voiceEntry)" type="button" class="voice-call-button" :class="{ 'in-call': state }"
    :disabled="!state && disabled"
    :title="state === 'connected' ? '通话中 · 点击挂断' : state === 'connecting' ? '连接中 · 点击取消' : '开始语音通话'"
    :aria-label="state ? `挂断 ${nodeId} 的通话` : `呼叫 ${nodeId}`" @pointerdown.stop @click.stop="click">
    <svg viewBox="0 0 20 20" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.5"
      stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <rect x="7" y="2" width="6" height="10" rx="3" />
      <path d="M5 9v1a5 5 0 0 0 10 0V9M10 15v3m-3 0h6" />
    </svg>
  </button>
</template>

<style scoped>
.voice-call-button { display: inline-grid; place-items: center; padding: 0; color: var(--text-primary); background: var(--bg-primary); border: 1px solid var(--border-medium); border-radius: 8px; width: 34px; min-height: 32px; cursor: pointer; flex-shrink: 0; }
.voice-call-button.in-call { color: var(--accent-green, #16804a); border-color: currentColor; }
.voice-call-button:disabled { opacity: .5; cursor: default; }
</style>

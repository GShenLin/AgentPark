<script setup lang="ts">
import { computed } from 'vue'
import WorkspaceSidePane from '../components/WorkspaceSidePane.vue'
import NodeVoiceCall from './NodeVoiceCall.vue'
import { useWorkspaceVoice } from './workspaceVoice'

const voice = useWorkspaceVoice()
const activeNodes = computed(() => voice.sessions.flatMap(({ graphId, nodeId, room }) => !room.active.value ? []
  : room.opened.value ? room.participants.value.filter(p => p.active).map(p => ({ graphId, nodeId: p.node })) : [{ graphId, nodeId }]))
const title = computed(() => activeNodes.value.length
  ? '语音通话 · ' + activeNodes.value.map(p => p.nodeId).join('、') : '通话记录')
</script>

<template>
  <WorkspaceSidePane v-if="voice.sessions.length" class="workspace-voice"
    storage-key="agentpark:voice-side-width" resize-label="调整通话面板宽度"
    :collapsed="!voice.expanded.value" aria-label="持续语音通话">
    <header>
      <button type="button" class="voice-toggle" :aria-expanded="voice.expanded.value"
        :title="title" @click="voice.expanded.value = !voice.expanded.value">
        <svg width="18" height="18" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.6"
          stroke-linecap="round" :class="{ active: activeNodes.length }" aria-hidden="true">
          <path d="M2 9v2m4-6v10m4-13v16m4-13v10m4-6v2" />
        </svg>
        <strong>{{ title }}</strong>
        <span>{{ voice.expanded.value ? '收起' : '展开' }}</span>
      </button>
      <button v-if="activeNodes.length && (!voice.expanded.value || voice.sessions.length > 1)"
        type="button" class="stop-all" @click="voice.stopAll">全部挂断</button>
    </header>
    <!-- Visibility must never control the lifetime of a call or screen capture. -->
    <div v-show="voice.expanded.value" class="workspace-voice-details">
      <NodeVoiceCall v-for="session in voice.sessions" :key="session.id" :session="session" @dismiss="voice.dismiss(session.id)" />
    </div>
  </WorkspaceSidePane>
</template>

<style scoped>
.workspace-voice.workspace-side-pane { max-width: min(760px, 50%); }
header, .voice-toggle { display: flex; align-items: center; min-width: 0; gap: 8px; }
header { flex: none; padding: 8px; border-bottom: 1px solid var(--border-subtle); }
button { border: 0; border-radius: 7px; padding: 8px; color: inherit; background: transparent; cursor: pointer; }
button:hover { background: var(--bg-hover); }
.voice-toggle { flex: 1; }
.voice-toggle strong { flex: 1; font-size: 14px; text-align: start; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.voice-toggle span { color: var(--text-secondary); }
.voice-toggle svg { flex: none; }
.active { color: var(--accent-green, #16804a); }
.stop-all { color: var(--ui-danger-text, var(--accent-red)); }
.workspace-voice-details { flex: 1; min-height: 0; display: flex; flex-direction: column; overflow-y: auto; overscroll-behavior: contain; }

@media (min-width: 761px) {
  .workspace-voice.is-collapsed { width: 46px; }
  .is-collapsed header, .is-collapsed .voice-toggle { flex-direction: column; min-height: 0; }
  .is-collapsed header { flex: 1; padding: 6px; }
  .is-collapsed .voice-toggle { flex: none; max-height: 65%; }
  .is-collapsed strong { writing-mode: vertical-rl; flex: auto; }
  .is-collapsed span, .is-collapsed .stop-all { writing-mode: vertical-rl; }
}
</style>

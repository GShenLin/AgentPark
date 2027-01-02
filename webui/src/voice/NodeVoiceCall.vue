<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { listMobileNodes, type MobileNode } from '../api'
import { useWorkspaceVoice, type WorkspaceVoiceSession } from './workspaceVoice'
import ConferenceParticipant from './ConferenceParticipant.vue'

const props = defineProps<{ session: WorkspaceVoiceSession }>()
const emit = defineEmits<{ dismiss: [] }>()
const workspace = useWorkspaceVoice()
const room = props.session.room
const graphId = props.session.graphId
const picking = ref(false), loading = ref(false), pickerError = ref('')
const nodes = ref<MobileNode[]>([]), selected = ref<string[]>([])
const pendingRecords = ref(new Set<number>())
function recordChanged(id: number, pending: boolean) {
  if (pending) pendingRecords.value.add(id)
  else pendingRecords.value.delete(id)
}
const available = computed(() => nodes.value.filter(node => node.type_id === 'agent_node'
  && !room.participants.value.some(participant => participant.node === node.id && participant.active)
  && !workspace.status(graphId, node.id)))
let requestVersion = 0


async function pick() {
  picking.value = !picking.value
  if (!picking.value) return
  const version = ++requestVersion
  loading.value = true; pickerError.value = ''; selected.value = []
  try {
    const result = await listMobileNodes('local', graphId)
    if (version === requestVersion) nodes.value = result
  } catch (cause) {
    if (version === requestVersion) pickerError.value = cause instanceof Error ? cause.message : String(cause)
  } finally { if (version === requestVersion) loading.value = false }
}
function join() {
  room.add(selected.value.filter(id => available.value.some(node => node.id === id)))
  selected.value = []; picking.value = false
}
watch(room.active, value => { if (!value) { requestVersion++; picking.value = false; loading.value = false } }, { flush: 'sync' })
</script>

<template>
  <section class="node-voice-call" aria-label="智能体语音通话">
    <div class="voice-status-bar">
      <strong v-if="room.active.value">{{ room.opened.value ? `通话中 · ${room.connected.value} 个智能体已接通` : '正在打开麦克风…' }}</strong>
      <strong v-else>通话已结束</strong>
    </div>
    <p v-if="room.error.value" class="voice-room-error" role="alert">{{ room.error.value }}</p>
    <div v-if="room.audio.value && room.opened.value" class="voice-participants">
      <ConferenceParticipant v-for="participant in room.participants.value" :key="participant.id" :participant-id="participant.id"
        :node-id="participant.node" :graph-id="graphId" :conversation-id="participant.conversationId" :audio="room.audio.value" :running="room.active.value && participant.active" @state="room.stateChanged"
        :can-retry="room.active.value && !workspace.status(graphId, participant.node, participant.conversationId)" @record="recordChanged"
        @retry="!workspace.status(graphId, participant.node, participant.conversationId) && room.add([participant.node], participant.conversationId)" />
    </div>
    <div v-else class="voice-participants-placeholder" />
    <div v-if="room.active.value && room.opened.value && picking" class="voice-picker">
      <strong>添加智能体加入通话</strong>
      <p class="voice-hint">从当前画板选择智能体，加入后彼此能听见。</p>
      <p v-if="loading">正在加载智能体…</p>
      <p v-else-if="pickerError" role="alert">{{ pickerError }}</p>
      <template v-else>
        <div class="voice-choices"><label v-for="node in available" :key="node.id"><input v-model="selected" type="checkbox" :value="node.id">{{ node.name || node.id }}</label></div>
        <p v-if="!available.length">没有其他可添加的智能体。</p>
        <button type="button" :disabled="!selected.length" @click="join">加入通话（{{ selected.length }}）</button>
      </template>
    </div>
    <footer class="voice-footer">
      <template v-if="room.active.value">
        <button type="button" :aria-pressed="room.muted.value" @click="room.toggleMute">{{ room.muted.value ? '打开麦克风' : '静音麦克风' }}</button>
        <button type="button" @click="room.stop">挂断本组</button>
        <button v-if="room.opened.value" class="voice-add" type="button" aria-label="添加智能体加入通话" title="添加智能体加入通话" :aria-expanded="picking" @click="pick">＋</button>
      </template>
      <button v-else type="button" :disabled="pendingRecords.size > 0" @click="emit('dismiss')">关闭</button>
    </footer>
  </section>
</template>

<style scoped>
.node-voice-call {
  --voice-background: var(--theme-panel-node-side-editor-input-background, var(--bg-primary));
  --voice-foreground: var(--theme-panel-node-side-editor-input-text, var(--text-primary));
  --voice-muted: var(--theme-panel-node-side-editor-muted-text, var(--text-secondary));
  --voice-border: var(--theme-panel-node-side-editor-input-border, var(--border-medium));
  --voice-error: var(--ui-danger-text, var(--accent-red));
  color: var(--voice-foreground);
  display: flex;
  flex-direction: column;
  flex: 1 0 320px;
  min-height: 0;
  min-width: 0;
  width: 100%;
  box-sizing: border-box;
  font-size: 13px;
  padding: 10px;
  gap: 8px;
  border-bottom: 1px solid var(--voice-border);
  background: var(--voice-background);
}
.node-voice-call:only-child {
  flex: 1 1 0;
  border-bottom: 0;
}
.voice-status-bar {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.voice-room-error { flex: none; margin: 0; }
.voice-participants {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  overflow-y: auto;
}
.voice-participants-placeholder { flex: 1; min-height: 0; }
.voice-footer {
  flex: none;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--border-subtle, var(--voice-border));
}
.voice-choices { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin: 8px 0; max-height: 20vh; overflow: auto; }
.voice-add { min-width: 36px; font-size: 18px; line-height: 1; margin-left: auto; }
.voice-picker { flex: none; padding: 10px; border: 1px solid var(--voice-border); border-radius: 8px; }
label { display: flex; align-items: center; gap: 4px; }
.voice-hint { color: var(--voice-muted); }
p { margin: 6px 0; overflow-wrap: anywhere; }
p[role=alert] { color: var(--voice-error); }
button { color: var(--voice-foreground); background: var(--voice-background); border: 1px solid var(--voice-border); border-radius: 8px; padding: 7px 10px; min-height: 34px; cursor: pointer; }
button:disabled { opacity: .5; cursor: default; }
select { color: var(--voice-foreground); background: var(--voice-background); border: 1px solid var(--voice-border); border-radius: 6px; padding: 4px; }
</style>

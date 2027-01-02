<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { useNodeVoiceCall } from '../composables/useNodeVoiceCall'
import type { ConferenceAudio } from './ConferenceAudio'
import { useVoiceDesktopTools } from './useVoiceDesktopTools'
import { useWorkspaceVoice } from './workspaceVoice'

const props = defineProps<{ participantId: number; nodeId: string; graphId: string; conversationId?: string; audio: ConferenceAudio; running: boolean; canRetry: boolean }>()
const emit = defineEmits<{ state: [id: number, active: boolean, connected: boolean]; record: [id: number, pending: boolean]; retry: [] }>()
const workspace = useWorkspaceVoice()
const voice = useNodeVoiceCall({ readComposer: target => workspace.composers.read(target),
  annotateScreen: drawing => desktop.draw(drawing),
  captureScreen: (id, display) => desktop.capture(id, display),
  desktopControl: {
    operate: (goal, hint) => desktop.desktopControl.operate(goal, hint),
    steer: instruction => desktop.desktopControl.steer(instruction),
    stop: () => desktop.desktopControl.stop(),
    pollStatus: () => desktop.desktopControl.pollStatus(),
  },
  editComposer: (target, edit) => workspace.composers.edit(target, edit), media: {
  acquire: async () => props.audio.input(props.nodeId),
  receive: stream => props.audio.receive(props.nodeId, stream),
  setPlaybackMuted: (renderer, muted) => props.audio.setPlaybackMuted(props.nodeId, renderer, muted),
  microphoneDiagnostic: () => props.audio.microphoneDiagnostic(),
  release: () => props.audio.leave(props.nodeId),
} })
const desktop = useVoiceDesktopTools(voice.desktopSession, voice.connected, voice.publishScreenImage)

const transcriptLines = computed(() => voice.lines?.value ?? [])
const liveUserText = computed(() => voice.userPartial?.value ?? '')
const liveAssistantText = computed(() => voice.assistantPartial?.value ?? '')
const hasTranscript = computed(() => transcriptLines.value.length > 0 || !!liveUserText.value || !!liveAssistantText.value)
const distinctTaskStatus = computed(() => voice.taskStatus.value && voice.taskStatus.value !== voice.error.value ? voice.taskStatus.value : '')

const transcriptEl = ref<HTMLElement | null>(null)
const stickToBottom = ref(true)
function onTranscriptScroll() {
  const el = transcriptEl.value
  if (!el) return
  stickToBottom.value = el.scrollHeight - el.scrollTop - el.clientHeight <= 36
}
function scrollToBottom() {
  const el = transcriptEl.value
  if (!el || !stickToBottom.value) return
  el.scrollTop = el.scrollHeight
}

watch(
  () => [
    transcriptLines.value.length,
    liveUserText.value,
    liveAssistantText.value,
    distinctTaskStatus.value,
    voice.error.value,
    desktop.error.value,
    voice.contextStatus.value,
    voice.feedbackStatus.value,
    voice.recordError.value,
  ],
  () => { void nextTick(scrollToBottom) },
)
watch([voice.active, voice.connected], () => emit('state', props.participantId, voice.active.value, voice.connected.value))
watch([voice.recordSaving, voice.recordError], () => emit('record', props.participantId, voice.recordSaving.value || !!voice.recordError.value), { flush: 'sync' })
watch(() => props.running, running => { if (!running) voice.hangup() })
onMounted(async () => {
  if (props.running) await voice.start(props.nodeId, props.graphId, props.conversationId)
  emit('state', props.participantId, voice.active.value, voice.connected.value)
})
</script>

<template>
  <article class="conference-participant">
    <header class="participant-header"><strong>{{ nodeId }}</strong><span>{{ voice.stage.value || '等待连接' }}</span></header>
    <div ref="transcriptEl" class="voice-transcript" @scroll="onTranscriptScroll">
      <p v-if="!hasTranscript && voice.connected.value" class="transcript-empty">直接说话即可，对话文字会持续向下刷新…</p>
      <div v-for="line in transcriptLines" :key="line.id" class="transcript-item" :class="'is-' + line.role">
        <span class="transcript-role">{{ line.role === 'user' ? '我' : nodeId }}</span>
        <div class="transcript-text">{{ line.text }}</div>
      </div>
      <div v-if="liveUserText" class="transcript-item is-user is-streaming">
        <span class="transcript-role">我</span>
        <div class="transcript-text">{{ liveUserText }}</div>
      </div>
      <div v-if="liveAssistantText" class="transcript-item is-assistant is-streaming">
        <span class="transcript-role">{{ nodeId }}</span>
        <div class="transcript-text">{{ liveAssistantText }}</div>
      </div>
      <p v-if="distinctTaskStatus" class="transcript-status">{{ distinctTaskStatus }}</p>
      <p v-if="voice.contextStatus.value" class="transcript-status" role="status">{{ voice.contextStatus.value }}</p>
      <p v-if="voice.feedbackStatus.value" class="transcript-status" role="status">{{ voice.feedbackStatus.value }}</p>
      <small v-if="voice.recordSaving.value" class="transcript-status">正在保存语音记录…</small>
      <p v-if="voice.error.value" class="transcript-alert" role="alert">{{ voice.error.value }}</p>
      <p v-if="desktop.error.value" class="transcript-alert" role="alert">{{ desktop.error.value }}</p>
      <p v-if="voice.recordError.value" class="transcript-alert" role="alert">{{ voice.recordError.value }}
        <button type="button" :disabled="voice.recordSaving.value" @click="voice.saveRecord">重试保存</button>
      </p>
    </div>
    <div v-if="voice.active.value" class="actions">
      <button v-if="voice.connected.value && desktop.drawn.value" type="button" @click="desktop.clear">清除标注</button>
      <button v-if="voice.connected.value" type="button" :aria-pressed="desktop.watching.value" @click="desktop.toggleWatch">{{ desktop.watching.value ? '关闭实时看屏' : '开启实时看屏' }}</button>
      <button v-if="voice.connected.value && desktop.operating.value" type="button" @click="desktop.stopNow">停止控屏</button>
      <button type="button" :aria-pressed="voice.playbackMuted.value" @click="voice.togglePlayback">{{ voice.playbackMuted.value ? '恢复收听' : '不收听此智能体' }}</button>
      <button type="button" @click="voice.hangup">挂断 {{ nodeId }}</button>
    </div>
    <div v-else-if="canRetry" class="actions">
      <button type="button" :disabled="voice.recordSaving.value || !!voice.recordError.value" @click="emit('retry')">重新呼叫 {{ nodeId }}</button>
      <small>设备连接恢复后可重新呼叫，其他智能体继续通话。</small>
    </div>
  </article>
</template>

<style scoped>
.conference-participant {
  display: flex;
  flex-direction: column;
  flex: 1 0 240px;
  min-height: 0;
  min-width: 0;
  color: var(--voice-foreground);
  padding: 8px 10px;
  border: 1px solid var(--voice-border);
  border-radius: 8px;
}
.conference-participant:only-child {
  flex: 1 1 0;
}
.participant-header, .actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.participant-header {
  flex: none;
  padding-bottom: 6px;
  border-bottom: 1px solid var(--border-subtle, var(--voice-border));
}
.participant-header span, small { color: var(--voice-muted); font-size: 12px; }
.voice-transcript {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overscroll-behavior: contain;
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 8px 2px;
}
.transcript-empty { margin: 0; color: var(--voice-muted); font-size: 12px; }
.transcript-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 9px;
  border-radius: 8px;
  max-width: 100%;
  box-sizing: border-box;
}
.transcript-item.is-user {
  background: var(--bg-secondary, rgba(127, 127, 127, 0.08));
}
.transcript-item.is-assistant {
  background: transparent;
  padding-inline: 2px;
}
.transcript-item.is-streaming { opacity: 0.85; }
.transcript-role { color: var(--voice-muted); font-size: 11px; line-height: 1.3; }
.transcript-text { font-size: 13px; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
.transcript-status { margin: 0; color: var(--voice-muted); font-size: 12px; overflow-wrap: anywhere; }
.transcript-alert { margin: 0; color: var(--voice-error); font-size: 12px; line-height: 1.45; overflow-wrap: anywhere; }
.actions {
  flex: none;
  padding-top: 8px;
  border-top: 1px solid var(--border-subtle, var(--voice-border));
}
button { color: var(--voice-foreground); background: var(--voice-background); border: 1px solid var(--voice-border); border-radius: 6px; padding: 6px 9px; cursor: pointer; }
</style>

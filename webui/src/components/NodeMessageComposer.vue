<script setup lang="ts">
import type { MessageAttachment } from '../composables/messageAttachments'
import type { AcpSlashCommand } from '../acpSessionApi'
import type { SkillTarget } from '../skillMentions'
import { computed, ref } from 'vue'
import { t } from '../i18n'
import { workspacePreferences } from '../workspacePreferences'
import VoiceCallButton from '../voice/VoiceCallButton.vue'
import ConversationComposerDock from './ConversationComposerDock.vue'
import MessageComposer from './MessageComposer.vue'
import QueuedMessages from './QueuedMessages.vue'

const props = defineProps<{
  target: { graphId: string; nodeId: string; sessionId?: string }
  attachments: MessageAttachment[]
  canSend: boolean
  disabled?: boolean
  sending: boolean
  uploading: boolean
  running: boolean
  voiceEnabled: boolean
  skillTarget: SkillTarget | null
  slashCommands?: readonly AcpSlashCommand[]
  goalActive?: boolean
  goalEnabled?: boolean
  goalTitle?: string
}>()
const waiting = computed(() => props.running && workspacePreferences.queueSend === 'wait')
const text = defineModel<string>('inputText', { required: true })
const skills = defineModel<string[]>('selectedSkills', { required: true })
const composer = ref<InstanceType<typeof MessageComposer> | null>(null)
defineExpose({ focusInput: () => composer.value?.focusInput() })
defineEmits<{
  'drop-input': [event: DragEvent]
  'paste-input': [event: ClipboardEvent]
  'remove-attachment': [index: number]
  'add-files': [files: File[]]
  'toggle-goal': []
  send: []
  openSession: [id: string]
}>()
</script>

<template>
  <ConversationComposerDock class="node-input-dock">
    <template #status>
      <QueuedMessages :graph-id="target.graphId" :node-id="target.nodeId" :session-id="target.sessionId" :refresh-key="sending"
        @open-session="$emit('openSession', $event)" />
    </template>
    <MessageComposer
      ref="composer"
      v-model:input-text="text"
      v-model:selected-skills="skills"
      :skill-target="skillTarget"
      :slash-commands="slashCommands"
      :attachments="attachments"
      :can-send="canSend && !waiting"
      :disabled="disabled"
      :sending="sending"
      :send-icon="!running"
      :send-label="waiting ? t('preferences.queue.waiting') : running ? t('nodeUi.queue') : t('nodeUi.send')"
      :placeholder="running && !waiting ? t('nodeUi.queuePlaceholder') : undefined"
      :is-uploading-files="uploading"
      :goal-active="goalActive"
      :goal-enabled="goalEnabled"
      :goal-title="goalTitle"
      @drop-input="$emit('drop-input', $event)"
      @paste-input="$emit('paste-input', $event)"
      @remove-attachment="$emit('remove-attachment', $event)"
      @add-files="$emit('add-files', $event)"
      @toggle-goal="$emit('toggle-goal')"
      @send="$emit('send')"
    >
      <template #actions>
        <VoiceCallButton v-if="voiceEnabled" :node-id="target.nodeId" :graph-id="target.graphId"
          :conversation-id="target.sessionId" :disabled="disabled || sending || uploading" />
      </template>
      <template #submit-actions><slot name="stop" /></template>
    </MessageComposer>
  </ConversationComposerDock>
</template>

<style scoped>
.node-input-dock { container: node-composer / inline-size; display: flex; flex-direction: column; max-height: min(65%, 560px); overflow: auto; }
.node-input-dock :deep(.conversation-composer-content) { flex-shrink: 0; }
.node-input-dock :deep(.queued-messages) { flex: 0 1 auto; min-height: 0; }
</style>

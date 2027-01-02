<script setup lang="ts">
import MessageComposerLayout from './MessageComposerLayout.vue'
import { mobileWorkspaceKey } from '../mobile/mobileWorkspaceContext'
import { t } from '../i18n'
import { computed, inject, ref } from 'vue'
import { attachmentPreviewHref, isImageAttachment, type MessageAttachment } from '../composables/messageAttachments'
import ActionButton from './ActionButton.vue'
import FileOpenLink from './FileOpenLink.vue'
import { memoryFileContextKey } from '../composables/useMemoryFilePreview'
import DangerButton from './DangerButton.vue'
import ExpandableTextarea from './ExpandableTextarea.vue'
import MentionPicker from './MentionPicker.vue'
import SlashCommandPicker from './SlashCommandPicker.vue'
import GroupMemberMentionPicker from '../groups/GroupMemberMentionPicker.vue'
import { composerTextInput } from '../composables/composerTextInput'
import { hasFileReferenceDragData } from './workspaceFileViewer'
import type { AcpSlashCommand } from '../acpSessionApi'
import type { GroupMentionOption } from '../groups/groupMentions'
import type { SkillTarget } from '../skillMentions'

const props = withDefaults(defineProps<{
  attachments: MessageAttachment[]
  inputText: string
  canSend: boolean
  isUploadingFiles: boolean
  goalActive?: boolean
  goalEnabled?: boolean
  goalTitle?: string
  audioInputEnabled?: boolean
  audioRecording?: boolean
  audioRecordingSupported?: boolean
  audioButtonLabel?: string
  audioButtonTitle?: string
  title?: string
  placeholder?: string
  sendIcon?: boolean
  sendLabel?: string
  disabled?: boolean
  sending?: boolean
  selectedSkills?: string[]
  skillTarget?: SkillTarget | null
  groupMentions?: readonly GroupMentionOption[]
  slashCommands?: readonly AcpSlashCommand[]
}>(), { title: '', placeholder: '', sendLabel: '' })
const mobile = inject(mobileWorkspaceKey, false)
const fileContext = inject(memoryFileContextKey, () => null)
const sendLocked = computed(() => props.disabled || props.sending)
const fileInput = ref<HTMLInputElement | null>(null)
const textarea = ref<InstanceType<typeof ExpandableTextarea> | null>(null)

function insertAtCaret(snippet: string) {
  const el = textarea.value?.getTextarea()
  if (!el || sendLocked.value) return
  const editor = composerTextInput(el)
  if (!editor) return
  editor.focus()
  const start = editor.selectionStart
  const end = editor.selectionEnd
  const needsSpace = start > 0 && /[A-Za-z0-9_./%+@＠\\-]/.test(editor.value[start - 1] ?? '')
  const insertion = (needsSpace ? ' ' : '') + snippet
  editor.replaceRange(insertion, start, end)
  editor.setSelectionRange(start + insertion.length, start + insertion.length)
}

defineExpose({ focusInput: () => textarea.value?.focusInput(), insertAtCaret })

function pickFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || [])
  input.value = ''
  if (files.length) emit('add-files', files)
}

const emit = defineEmits<{
  'add-files': [files: File[]]
  'update:inputText': [value: string]
  'update:selectedSkills': [skills: string[]]
  'drop-input': [event: DragEvent]
  'paste-input': [event: ClipboardEvent]
  'remove-attachment': [index: number]
  'toggle-goal': []
  'toggle-audio-recording': []
  send: []
}>()

function onInputKeyDown(event: KeyboardEvent) {
  if (event.defaultPrevented || event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  // Holding Enter to confirm a mention must not send on the next repeated keydown.
  if (event.repeat) return
  if (props.canSend && !props.isUploadingFiles && !sendLocked.value) emit('send')
}

function onInputDragOver(event: DragEvent) {
  event.preventDefault()
  if (event.dataTransfer && hasFileReferenceDragData(event.dataTransfer)) {
    event.dataTransfer.dropEffect = 'copy'
  }
}

function onInputDrop(event: DragEvent) {
  event.preventDefault()
  event.stopPropagation()
  if (!props.disabled) emit('drop-input', event)
}

</script>

<template>
  <MessageComposerLayout :mobile="mobile" :send-label="sendLabel || t('nodeUi.send')"
    :send-icon="sendIcon || !sendLabel" :send-disabled="!canSend || isUploadingFiles || sendLocked" @send="emit('send')" :aria-busy="sending" @dragover="onInputDragOver" @drop.prevent.stop="!disabled && emit('drop-input', $event)">
    <template #attachments>
      <div v-if="attachments.length > 0" class="attachment-list">
        <div
          v-for="(file, index) in attachments"
          :key="file.path"
          class="attachment-item"
          :class="isImageAttachment(file) ? 'attachment-item-image' : 'attachment-item-file'"
        >
          <FileOpenLink
            v-if="isImageAttachment(file) && attachmentPreviewHref(file, fileContext())"
            class="attachment-thumb-link"
            :href="file.path"
            target="_blank"
            rel="noreferrer"
            :title="file.path"
          >
            <img class="attachment-thumb" :src="attachmentPreviewHref(file, fileContext())" :alt="file.name" loading="lazy" />
          </FileOpenLink>
          <FileOpenLink v-if="!isImageAttachment(file)" :href="file.path" class="attachment-name" :title="file.path">{{ file.name }}</FileOpenLink>
          <DangerButton
            class="attachment-remove"
            icon
            compact
            :disabled="disabled"
            :aria-label="t('nodeUi.removePath', { path: file.name })"
            :title="t('nodeUi.removeAttachment')"
            @click="emit('remove-attachment', index)"
          >
            <svg viewBox="0 0 12 12" aria-hidden="true">
              <path d="M2.5 2.5l7 7M9.5 2.5l-7 7" />
            </svg>
          </DangerButton>
        </div>
      </div>
    </template>
    <template #default>
      <MentionPicker v-slot="inputAttrs" :text="inputText" :skills="selectedSkills ?? []" :target="skillTarget"
        :disabled="sendLocked" @update:text="emit('update:inputText', $event)" @update:skills="emit('update:selectedSkills', $event)">
        <GroupMemberMentionPicker v-slot="groupMentionAttrs" :text="inputText" :options="groupMentions" :disabled="sendLocked"
          @update:text="emit('update:inputText', $event)">
          <SlashCommandPicker v-slot="slashAttrs" :text="inputText" :commands="slashCommands" :disabled="sendLocked"
            @update:text="emit('update:inputText', $event)">
            <ExpandableTextarea
              ref="textarea"
              :aria-controls="slashAttrs.ariaControls ?? groupMentionAttrs.ariaControls ?? inputAttrs.ariaControls"
              :aria-activedescendant="slashAttrs.ariaActivedescendant ?? groupMentionAttrs.ariaActivedescendant ?? inputAttrs.ariaActivedescendant"
              :model-value="inputText"
              :file-mentions="!!skillTarget"
              :title="title || t('nodeUi.nodeInput')"
              :aria-label="title || t('nodeUi.nodeInput')"
              :disabled="disabled"
              :rows="mobile ? 1 : 2"
              :min-height="mobile ? '44px' : '52px'"
              max-height="min(240px, 36dvh)"
              inline-only
              :placeholder="placeholder || t(mobile ? 'mobile.messagePlaceholder' : 'nodeUi.inputPlaceholder')"
              @update:model-value="emit('update:inputText', $event)"
              @keydown="onInputKeyDown"
              @paste="!disabled && emit('paste-input', $event)"
              @dragover="onInputDragOver"
              @drop="onInputDrop"
            />
          </SlashCommandPicker>
        </GroupMemberMentionPicker>
      </MentionPicker>
    </template>
    <template #tools>
      <input ref="fileInput" class="attachment-picker" type="file" multiple :aria-label="t('nodeUi.addAttachments')" :disabled="disabled || isUploadingFiles" @change="pickFiles" />
      <ActionButton :disabled="disabled || isUploadingFiles" :title="t('nodeUi.addImageFile')" @click="fileInput?.click()">{{ t('nodeUi.addAttachments') }}</ActionButton>
      <button
        v-if="goalEnabled"
        class="goal-btn"
        :class="{ active: goalActive }"
        type="button"
        :title="goalTitle || (goalActive ? t('nodeUi.disableGoal') : t('nodeUi.enableGoal'))"
        :disabled="disabled || !goalEnabled"
        @click="emit('toggle-goal')"
      >
        {{ t('nodeUi.goal') }}
      </button>
      <button
        v-if="audioInputEnabled"
        class="record-btn"
        :class="{ active: audioRecording }"
        type="button"
        :disabled="disabled || !audioRecordingSupported || isUploadingFiles"
        :title="audioButtonTitle || (audioRecording ? t('nodeUi.stopRecordingAttach') : t('nodeUi.startRecording'))"
        @click="emit('toggle-audio-recording')"
      >
        {{ audioButtonLabel || (audioRecording ? t('nodeUi.stopAudio') : t('nodeUi.recordAudio')) }}
      </button>
      <slot name="actions" />
      <span v-if="isUploadingFiles" class="section-hint" role="status">{{ t('nodeUi.uploadingFiles') }}</span>
    </template>
    <template #submit-actions><slot name="submit-actions" /></template>
  </MessageComposerLayout>
</template>


<style scoped src="./MessageComposer.css"></style>

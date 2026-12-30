<script setup lang="ts">
import type { ClipboardMessage } from '../messageClipboard'
import { skillSelectionPart } from '../skillMentions'
import { computed } from 'vue'
import { type FileReadContext, type MessageEnvelope } from '../api'
import { t } from '../i18n'
import { useMarkdownInteractions } from '../composables/useMarkdownInteractions'
import MarkdownInteractionDialogs from './MarkdownInteractionDialogs.vue'
import MemoryMetadataDisclosure from './MemoryMetadataDisclosure.vue'
import MemoryMessageActions from './MemoryMessageActions.vue'
import MemoryResourcePart from './MemoryResourcePart.vue'
import MemoryResponseMetadataPart from './MemoryResponseMetadataPart.vue'
import MemoryToolCallPart from './MemoryToolCallPart.vue'
import VoiceRecordPart from '../voice/VoiceRecordPart.vue'
import { voiceRecordData } from '../voice/voiceRecord'
import { renderConversationMarkdown } from './memoryMarkdown'
import { memoryClipboardMessage } from './memoryMessageText'
import {
  isResponseMetadataPart,
  memoryMessageDisplayParts,
  normalizeMemoryRole,
  responseMetadataPartData,
} from './memoryFeedTools'

const props = withDefaults(defineProps<{
  message: MessageEnvelope
  markdownPreview: boolean
  fileContext?: FileReadContext | null
  showActions?: boolean
  showBranch?: boolean
  branchDisabled?: boolean
  branchTitle?: string
  deleteTitle?: string
  timeBelow?: boolean
  metadataDisclosure?: boolean
  metadataDeferred?: boolean
  ensureMetadata?: () => Promise<void>
}>(), {
  showActions: true,
  showBranch: false,
  branchDisabled: false,
  metadataDisclosure: true,
  metadataDeferred: false,
})

const emit = defineEmits<{
  (event: 'save', text: string): void
  (event: 'copy', message: ClipboardMessage): void
  (event: 'branch', message: MessageEnvelope): void
  (event: 'delete', message: MessageEnvelope | MessageEnvelope[]): void
}>()

function escapeHtml(value: string) {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function shouldRenderMarkdown() {
  return normalizeMemoryRole(String((props.message as any)?.role || 'assistant')) !== 'user'
}

function renderFeedMarkdown(text: string) {
  let raw = String(text || '')
  if (!raw) return ''
  if (raw.startsWith('returncode:') && raw.includes('--- stdout ---')) {
    raw = '```text\n' + raw + '\n```'
  }
  try {
    return renderConversationMarkdown(raw, { context: markdownInteractions.fileContext() })
  } catch {
    return `<pre>${escapeHtml(raw)}</pre>`
  }
}

function isAssistantProgressMeta(part: unknown) {
  return !!(part && typeof part === 'object' && String((part as any).type || '') === 'meta' && String((part as any)?.meta?.kind || '') === 'assistant_progress')
}

function isToolImageMeta(part: unknown) {
  return !!(part && typeof part === 'object' && String((part as any).type || '') === 'meta' && String((part as any)?.meta?.kind || '') === 'tool_image')
}

function toolImageCaption(part: unknown) {
  if (!isToolImageMeta(part)) return ''
  const meta = (part as any).meta || {}
  return String(meta.caption || meta.tool_name || '').trim()
}

const copyContent = computed(() => memoryClipboardMessage(props.message))
const canCopy = computed(() => !!copyContent.value.text || copyContent.value.attachments.length > 0)

function canDelete() {
  return !!String((props.message as any)?.id || '').trim()
}

const canBranch = computed(() => props.showBranch && canDelete())

function deletableMessages() {
  const associated = (props.message as any)?.__associatedMetadataMessages
  return Array.isArray(associated) && associated.length > 0 ? [props.message, ...associated] : props.message
}

const displayParts = computed(() => memoryMessageDisplayParts(props.message, props.metadataDisclosure))
const markdownInteractions = useMarkdownInteractions({
  message: () => props.message,
  metadata: () => ({ deferred: props.metadataDeferred, load: props.ensureMetadata }),
  context: props.fileContext !== undefined ? () => props.fileContext ?? null : undefined,
})
const renderedParts = computed(() => {
  const markdownEnabled = props.markdownPreview && shouldRenderMarkdown()
  const fileContext = markdownEnabled ? markdownInteractions.fileContext() : null
  return displayParts.value.map((entry) => {
    if (entry.kind !== 'associated_metadata' && markdownEnabled && !voiceRecordData(entry.part)) {
      const type = String((entry.part as any)?.type || '')
      if (type === 'text') {
        const raw = String((entry.part as any)?.text || '')
        let source = raw
        if (source && source.startsWith('returncode:') && source.includes('--- stdout ---')) {
          source = '```text\n' + source + '\n```'
        }
        let html = ''
        if (source) {
          try {
            html = renderConversationMarkdown(source, { context: fileContext })
          } catch {
            html = `<pre>${escapeHtml(source)}</pre>`
          }
        }
        return { ...entry, markdownHtml: html }
      }
    }
    return { ...entry, markdownHtml: null as string | null }
  })
})
void renderFeedMarkdown
</script>

<template>
  <div class="feed-parts" :class="{ 'with-header': $slots.header }">
    <div class="feed-message-content">
      <slot name="header" />
      <div class="feed-part-list">
        <template v-for="entry in renderedParts" :key="entry.key">
          <MemoryMetadataDisclosure
            v-if="entry.kind === 'associated_metadata'"
            :created-at="entry.createdAt"
            :default-expanded="false"
          >
            <MemoryResponseMetadataPart
              v-for="(part, index) in entry.parts"
              :key="index"
              :data="responseMetadataPartData(part)"
            />
          </MemoryMetadataDisclosure>
          <template v-else>
            <VoiceRecordPart v-if="voiceRecordData(entry.part)" :record="voiceRecordData(entry.part)!" />
            <div
              v-else-if="entry.markdownHtml !== null"
              class="feed-text markdown-part"
              v-html="entry.markdownHtml"
              @click="markdownInteractions.handleClick"
            ></div>
            <div v-else-if="String((entry.part as any)?.type || '') === 'text'" class="feed-text">{{ String((entry.part as any)?.text || '') }}</div>
            <MemoryResourcePart v-else-if="String((entry.part as any)?.type || '') === 'resource'" :part="entry.part as Record<string, unknown>" />
            <MemoryToolCallPart v-else-if="String((entry.part as any)?.type || '') === 'tool_call'" :part="entry.part as Record<string, unknown>" />
            <MemoryResponseMetadataPart
              v-else-if="isResponseMetadataPart(entry.part)"
              :data="responseMetadataPartData(entry.part)"
            />
            <div v-else-if="isAssistantProgressMeta(entry.part)" class="progress-context-note">{{ t('memory.excludedFromContext') }}</div>
            <div v-else-if="isToolImageMeta(entry.part)" v-show="toolImageCaption(entry.part)" class="tool-image-caption">{{ toolImageCaption(entry.part) }}</div>
            <div v-else-if="skillSelectionPart(entry.part).length" class="feed-skill-selection">
              {{ skillSelectionPart(entry.part).map(name => `@${name}`).join(' · ') }}
            </div>
            <pre v-else class="feed-structured">{{ JSON.stringify(entry.part, null, 2) }}</pre>
          </template>
        </template>
      </div>
    </div>
    <MemoryMessageActions
      v-if="(showActions && (canCopy || canDelete() || canBranch)) || (timeBelow && message.created_at)"
      class="feed-actions"
      :show-save="showActions && !!copyContent.text"
      :show-copy="showActions && canCopy"
      :show-branch="showActions && canBranch"
      :branch-disabled="branchDisabled"
      :branch-title="branchTitle"
      :show-delete="showActions && canDelete()"
      :delete-title="deleteTitle"
      :created-at="timeBelow ? message.created_at : undefined"
      @save="emit('save', copyContent.text)"
      @copy="emit('copy', copyContent)"
      @branch="emit('branch', props.message)"
      @delete="emit('delete', deletableMessages())"
    />
    <MarkdownInteractionDialogs :interaction="markdownInteractions" />
  </div>
</template>

<style scoped>
.feed-parts, .feed-part-list { display: flex; flex-direction: column; min-width: 0; }
.feed-parts { padding: 10px; gap: 8px; }
.feed-parts.with-header { padding: 0; }
.feed-message-content, .feed-part-list { gap: inherit; min-width: 0; }
.with-header .feed-part-list { padding: 10px; }
.feed-actions { align-self: flex-end; margin-top: 2px; }
.feed-text { white-space: pre-wrap; word-break: break-word; line-height: 1.55; }
.feed-text.markdown-part { white-space: normal; }
.feed-skill-selection { align-self: flex-start; padding: 2px 7px; border-radius: 6px; background: var(--bg-secondary); color: var(--text-accent); font-size: 12px; overflow-wrap: anywhere; }
.progress-context-note { align-self: flex-start; padding: 2px 7px; border-radius: 999px; color: rgba(125, 211, 252, 0.9); background: rgba(14, 116, 144, 0.16); font-size: var(--theme-panel-memory-panel-font-small, 11px); }
.tool-image-caption { align-self: flex-start; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', monospace; color: var(--text-secondary); font-size: var(--theme-panel-memory-panel-font-small, 11px); line-height: 1.35; overflow-wrap: anywhere; }
.feed-structured { margin: 0; padding: 8px; border-radius: 8px; background: var(--bg-secondary); overflow: auto; font-size: var(--theme-panel-memory-panel-font-ui, 12px); }
:deep(.feed-text.markdown-part p) { margin: 0 0 8px 0; }
:deep(.feed-text.markdown-part p:last-child) { margin-bottom: 0; }
:deep(.feed-text.markdown-part pre) { margin: 8px 0; padding: 10px; border-radius: 8px; background: var(--bg-secondary); overflow: auto; }
:deep(.feed-text.markdown-part .markdown-code-block pre) { margin: 0; padding: 10px 48px 34px 10px; background: transparent; }
:deep(.feed-text.markdown-part code) { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', monospace; }
:deep(.feed-text.markdown-part ul), :deep(.feed-text.markdown-part ol) { margin: 6px 0 6px 18px; padding: 0; }
:deep(.feed-text.markdown-part li) { margin: 2px 0; }
:deep(.feed-text.markdown-part a) { color: rgba(125, 211, 252, 0.96); cursor: pointer; }
:deep(.feed-text.markdown-part img) { display: block; width: auto; max-width: min(240px, 100%); max-height: 180px; height: auto; margin: 8px 0; border-radius: 8px; object-fit: contain; cursor: zoom-in; }
</style>

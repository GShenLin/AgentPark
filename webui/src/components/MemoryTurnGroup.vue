<script setup lang="ts">
import type { ClipboardMessage } from '../messageClipboard'
import { appErrorMessage } from '../appErrorMessage'
import { computed, toRef } from 'vue'
import { useMemoryTurnDetails } from './useMemoryTurnDetails'
import type { LoadMemoryTurnDetails, MessageEnvelope } from '../api'
import type { NetworkRetry } from '../liveActivity'
import MemoryMetadataMessage from './MemoryMetadataMessage.vue'
import MemoryMessageParts from './MemoryMessageParts.vue'
import MemoryNetworkRetry from './MemoryNetworkRetry.vue'
import MemoryProgressGroup from './MemoryProgressGroup.vue'
import MemoryTurnUsage from './MemoryTurnUsage.vue'
import { memoryTurnSegments } from './memoryTurnSegments'
import {
  feedRoleClass,
  isToolImageMessage,
  memoryRoleLabel,
  type FeedTurnEntry,
} from './memoryFeedTools'
import { t } from '../i18n'
import { workspacePreferences } from '../workspacePreferences'

const props = withDefaults(defineProps<{
  entry: FeedTurnEntry
  markdownPreview: boolean
  compact?: boolean
  showBranch?: boolean
  branchDisabled?: boolean
  branchTitle?: string
  networkRetry?: NetworkRetry | null
  loadTurnDetails: LoadMemoryTurnDetails
}>(), {
  compact: false,
  showBranch: false,
  branchDisabled: false,
})

const emit = defineEmits<{
  (event: 'save', text: string): void
  (event: 'copy', message: ClipboardMessage): void
  (event: 'branch', message: MessageEnvelope): void
  (event: 'delete', target: MessageEnvelope | MessageEnvelope[] | { kind: 'turn'; userMessage: MessageEnvelope }): void
}>()

const details = useMemoryTurnDetails(toRef(props, 'entry'), () => props.loadTurnDetails)
const displayEntry = details.displayEntry
const metadataDeferred = computed(() => !!details.summary.value?.has_metadata && !details.loaded.value)
const tokenUsage = computed(() => new Map(props.entry.dialogueMessages.map(message => [message.id, message.token_usage])))
const contentBlocks = computed(() => {
  const blocks = memoryTurnSegments(displayEntry.value, details.summary.value, details.loaded.value)
  return workspacePreferences.progress === 'answers'
    ? blocks.filter(block => block.type === 'message' && (feedRoleClass(block.message.role || '') !== 'progress' || isToolImageMessage(block.message)))
    : blocks
})
const loading = details.loading
const loadError = details.error
const ensureMetadata = details.load

</script>

<template>
  <section class="turn-group expanded" :class="{ compact }" :data-turn-key="entry.key">
    <div class="turn-content">
      <p v-if="loadError" class="turn-load-error" role="alert">{{ appErrorMessage(loadError) }}</p>
      <article class="turn-message role-user" :aria-label="t('memory.user')">
        <MemoryMessageParts
          :message="displayEntry.userMessage"
          :markdown-preview="markdownPreview"
          :show-branch="showBranch"
          :branch-disabled="branchDisabled"
          :branch-title="branchTitle"
          :delete-title="t('memory.deleteTurn')"
          time-below
          :metadata-deferred="metadataDeferred"
          :ensure-metadata="ensureMetadata"
          @save="emit('save', $event)"
          @copy="emit('copy', $event)"
          @branch="emit('branch', $event)"
          @delete="emit('delete', { kind: 'turn', userMessage: displayEntry.userMessage })"
        />
      </article>
      <MemoryNetworkRetry v-if="networkRetry" :retry="networkRetry" />

      <template v-for="block in contentBlocks" :key="block.key">
        <MemoryProgressGroup
          v-if="block.type === 'progress_group'"
          :entry="block"
          :markdown-preview="markdownPreview"
          :compact="compact"
          :show-branch="showBranch"
          :branch-disabled="branchDisabled"
          :branch-title="branchTitle"
          :processing="block.processing"
          :sealed="block.sealed"
          :completed="block.completed"
          :lazy-load="block.lazyLoad"
          :loading="loading && block.lazyLoad"
          :summary="block.summary"
          @save="emit('save', $event)"
          @copy="emit('copy', $event)"
          @branch="emit('branch', $event)"
          @delete="emit('delete', $event)"
          @request-load="details.request"
        />

        <article
          v-else
          class="turn-message"
          :class="feedRoleClass(String(block.message.role || '')) === 'system' ? 'role-system' : 'role-assistant'"
          :aria-label="memoryRoleLabel(feedRoleClass(String(block.message.role || '')), String(block.message.role || ''))"
        >
          <MemoryMessageParts
            :message="block.message"
            :markdown-preview="markdownPreview"
            :show-branch="showBranch"
            :branch-disabled="branchDisabled"
            :branch-title="branchTitle"
            time-below
            :metadata-deferred="metadataDeferred"
            :ensure-metadata="ensureMetadata"
            @save="emit('save', $event)"
            @copy="emit('copy', $event)"
            @branch="emit('branch', $event)"
            @delete="emit('delete', $event)"
          />
          <MemoryTurnUsage :usage="tokenUsage.get(block.message.id)" />
        </article>
      </template>

      <MemoryMetadataMessage
        v-for="(message, index) in displayEntry.metadataMessages"
        :key="String((message as any)?.id || `final-metadata-${index}`)"
        :message="message"
        :markdown-preview="markdownPreview"
        @save="emit('save', $event)"
        @copy="emit('copy', $event)"
        @delete="emit('delete', $event)"
      />
      <MemoryMetadataMessage
        v-if="metadataDeferred"
        :message="null"
        :markdown-preview="markdownPreview"
        deferred
        :loading="loading"
        @request-load="details.request"
      />
    </div>
  </section>
</template>

<style scoped>
.turn-load-error { color: #f87171; padding: 8px 10px; }
.turn-group { flex: 0 0 auto; border: 1px solid var(--border-light); border-radius: 10px; background: var(--bg-secondary); overflow: visible; }
.turn-content { display: flex; flex-direction: column; gap: 10px; padding: 10px; }
.turn-message :deep(.feed-message-content) { border: 1px solid var(--border-light); border-radius: 8px; background: var(--bg-secondary); }
.turn-message.role-user :deep(.feed-message-content) { border-left: 4px solid rgba(56, 189, 248, 0.65); }
.turn-message.role-assistant :deep(.feed-message-content) { border-left: 4px solid rgba(34, 197, 94, 0.65); }
.turn-message.role-system :deep(.feed-message-content) { border-left: 4px solid rgba(248, 113, 113, 0.72); }
.turn-message.role-metadata :deep(.feed-message-content) { border-left: 4px solid rgba(167, 139, 250, 0.72); background: rgba(76, 29, 149, 0.1); }
.turn-message.role-tool :deep(.feed-message-content) { border-left: 4px solid rgba(244, 114, 182, 0.68); }
.turn-pending { padding: 9px 10px; border: 1px dashed var(--border-light); border-radius: 8px; color: var(--text-secondary); font-size: 12px; }
.turn-group.compact { min-width: 0; }
.turn-group.compact .turn-content { gap: 9px; padding: 9px; }
</style>

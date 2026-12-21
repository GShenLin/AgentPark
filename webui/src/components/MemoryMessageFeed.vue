<script setup lang="ts">
import type { MessageEnvelope } from '../api'
import type { ClipboardMessage } from '../messageClipboard'
import { useVirtualizer } from '@tanstack/vue-virtual'
import { computed, markRaw, onBeforeUnmount, toRef } from 'vue'
import type { SessionScrollPosition } from '../composables/nodeSessionScrollPositions'
import type { ConversationFeedContent } from './conversationFeedContent'
import type { ConversationDeletion } from '../composables/deleteConversationMessages'
import { buildLiveResponses, responseOwner, type LiveResponse } from '../liveResponses'
import { readNetworkRetry } from '../liveActivity'
import MemoryMessageParts from './MemoryMessageParts.vue'
import MemoryTurnGroup from './MemoryTurnGroup.vue'
import MemoryLiveMessage from './MemoryLiveMessage.vue'
import MessageSelectionSendHost from './MessageSelectionSendHost.vue'
import { feedRoleClass, useMemoryTurnEntries } from './memoryFeedTools'
import { workspacePreferences } from '../workspacePreferences'

const VIRTUALIZE_MIN_ITEMS = 40
const VIRTUAL_ESTIMATE_SIZE = 140
const VIRTUAL_GAP = 8

const props = withDefaults(defineProps<ConversationFeedContent & {
  scrollElement?: HTMLElement | null
  scrollPosition?: SessionScrollPosition
}>(), { wordWrap: true, scrollElement: null })
const emit = defineEmits<{
  (event: 'saveMessage', text: string): void
  (event: 'copyMessage', message: ClipboardMessage): void
  (event: 'branchMessage', message: MessageEnvelope): void
  (event: 'deleteMessage', target: ConversationDeletion): void
}>()
const feedEntries = useMemoryTurnEntries(toRef(props, 'messages'))
const turns = computed(() => feedEntries.value.filter(entry => entry.type === 'turn'))

function visibleHistory(entry: typeof feedEntries.value[number]) {
  if (workspacePreferences.progress !== 'answers' || entry.type === 'turn') return true
  const role = feedRoleClass(entry.message.role || '')
  return role === 'user' || role === 'assistant' || role === 'system'
}

// Decouple immutable history computation from high-frequency live streaming chunks.
const visibleHistoryEntries = computed(() => feedEntries.value.filter(visibleHistory))
const networkRetry = computed(() => readNetworkRetry(props.activityBlocks))

const liveResponses = computed(() =>
  buildLiveResponses(
    props.responseState,
    props.liveMessage || '',
    props.thinkingMessage || '',
    props.activityBlocks || [],
  ),
)

const liveOwnership = computed(() => {
  const byOwner = new Map<string, LiveResponse[]>()
  const unowned: LiveResponse[] = []
  for (const response of liveResponses.value) {
    const owner = responseOwner(response, props.messages)
    if (owner) {
      const bucket = byOwner.get(owner)
      if (bucket) bucket.push(response)
      else byOwner.set(owner, [response])
    } else {
      unowned.push(response)
    }
  }
  return { byOwner, unowned }
})

const virtualEnabled = computed(
  () => Boolean(props.scrollElement) && visibleHistoryEntries.value.length >= VIRTUALIZE_MIN_ITEMS,
)

const getScrollElement = () => props.scrollElement ?? null
const estimateSize = () => VIRTUAL_ESTIMATE_SIZE
const getItemKey = (index: number) => visibleHistoryEntries.value[index]?.key ?? index
const measureElement = (element: Element) => {
  const height = typeof element.getBoundingClientRect === 'function'
    ? Math.round(element.getBoundingClientRect().height)
    : 0
  return height > 0 ? height : VIRTUAL_ESTIMATE_SIZE
}
const observeElementRect = (
  instance: { scrollElement: HTMLElement | null },
  cb: (rect: { width: number; height: number }) => void,
) => {
  const el = instance.scrollElement
  if (!el) return
  const notify = () => cb({
    width: el.clientWidth || 800,
    height: el.clientHeight || (typeof el.getBoundingClientRect === 'function' ? el.getBoundingClientRect().height : 0) || 600,
  })
  notify()
  if (typeof ResizeObserver === 'undefined') return
  const observer = new ResizeObserver(notify)
  observer.observe(el)
  return () => observer.disconnect()
}

function estimateInitialOffset() {
  const position = props.scrollPosition
  if (position && position.top !== undefined && position.atBottom !== true) {
    return position.top
  }
  const entries = visibleHistoryEntries.value
  if (!entries.length) return 0
  const cached = new Map((position?.measurements ?? []).map(item => [item.key, item.size]))
  let total = 0
  for (let i = 0; i < entries.length; i += 1) {
    total += cached.get(entries[i]!.key) ?? VIRTUAL_ESTIMATE_SIZE
    if (i > 0) total += VIRTUAL_GAP
  }
  const viewport = props.scrollElement?.clientHeight || 600
  return Math.max(0, total - viewport)
}

const virtualizer = useVirtualizer<HTMLElement, Element>(
  computed(() => ({
    enabled: virtualEnabled.value,
    count: virtualEnabled.value ? visibleHistoryEntries.value.length : 0,
    getScrollElement,
    estimateSize,
    gap: VIRTUAL_GAP,
    anchorTo: 'end' as const,
    scrollEndThreshold: 80,
    initialOffset: estimateInitialOffset,
    initialMeasurementsCache: props.scrollPosition?.measurements ?? [],
    overscan: 8,
    initialRect: { width: 800, height: props.scrollElement?.clientHeight || 600 },
    getItemKey,
    measureElement,
    observeElementRect,
  })),
)

const virtualRows = computed(() => (virtualEnabled.value ? virtualizer.value.getVirtualItems() : []))
const virtualTotalSize = computed(() => (virtualEnabled.value ? virtualizer.value.getTotalSize() : 0))
const virtualPaddingTop = computed(() => (virtualRows.value.length ? virtualRows.value[0]!.start : 0))
const virtualPaddingBottom = computed(() => {
  const rows = virtualRows.value
  if (!rows.length) return 0
  return Math.max(0, virtualTotalSize.value - rows[rows.length - 1]!.end)
})

function jumpToVirtualTurn(key: string) {
  if (!virtualEnabled.value) return false
  const index = visibleHistoryEntries.value.findIndex(entry => entry.key === key)
  if (index < 0) return false
  virtualizer.value.scrollToIndex(index, { align: 'start' })
  return true
}

onBeforeUnmount(() => {
  if (virtualEnabled.value && props.scrollPosition) {
    props.scrollPosition.measurements = markRaw(virtualizer.value.takeSnapshot())
  }
})
defineExpose({ turns, virtualRows, virtualTotalSize, jumpToVirtualTurn })

function measureVirtualRow(el: unknown) {
  if (el === null) {
    virtualizer.value.measureElement(null)
  } else if (el && typeof (el as Element).getAttribute === 'function') {
    virtualizer.value.measureElement(el as Element)
  }
}

function ownedLiveResponses(entry: typeof feedEntries.value[number]): LiveResponse[] {
  if (entry.type !== 'turn' || !entry.userMessage.id) return []
  return liveOwnership.value.byOwner.get(entry.userMessage.id) ?? []
}
</script>

<template>
    <div
      v-if="virtualEnabled"
      class="virtual-feed-window"
      :style="{ paddingTop: `${virtualPaddingTop}px`, paddingBottom: `${virtualPaddingBottom}px` }"
    >
      <div
        v-for="vRow in virtualRows"
        :key="String(vRow.key)"
        :data-index="vRow.index"
        :ref="measureVirtualRow"
        class="virtual-feed-row"
      >
        <template v-for="entry in [visibleHistoryEntries[vRow.index]!]" :key="entry.key">
          <slot v-if="entry.type === 'message'" name="message" :message="entry.message">
            <div
              class="feed-item"
              :class="`role-${feedRoleClass(String((entry.message as any)?.role || 'assistant'))}`"
            >
              <MemoryMessageParts
                :message="entry.message"
                :markdown-preview="markdownPreview"
                :show-branch="canBranch"
                :branch-disabled="branchDisabled"
                :branch-title="branchTitle"
                time-below
                @save="emit('saveMessage', $event)"
                @copy="emit('copyMessage', $event)"
                @branch="emit('branchMessage', $event)"
                @delete="emit('deleteMessage', $event)"
              />
            </div>
          </slot>
          <MemoryTurnGroup
            v-else
            :entry="entry"
            :network-retry="networkRetry?.userMessageId === entry.userMessage.id ? networkRetry : null"
            :compact="compact"
            :show-branch="canBranch"
            :branch-disabled="branchDisabled"
            :branch-title="branchTitle"
            :load-turn-details="loadTurnDetails"
            :markdown-preview="markdownPreview"
            @save="emit('saveMessage', $event)"
            @copy="emit('copyMessage', $event)"
            @branch="emit('branchMessage', $event)"
            @delete="emit('deleteMessage', $event)"
          />
          <MemoryLiveMessage
            v-for="response in ownedLiveResponses(entry)"
            :key="`live-${response.id}`"
            :live-message="response.text"
            :thinking-message="response.thinking_text"
            :activity-message="response.is_streaming ? activityMessage || '' : ''"
            :activity-blocks="response.activity_blocks"
            :streaming="response.is_streaming"
            :node-id="nodeId || ''"
            :graph-id="graphId || ''"
            :markdown-preview="markdownPreview"
            :word-wrap="wordWrap"
            @save-message="emit('saveMessage', $event)"
            @copy-message="emit('copyMessage', $event)"
          />
        </template>
      </div>
    </div>
    <template v-else v-for="entry in visibleHistoryEntries" :key="entry.key">
      <slot v-if="entry.type === 'message'" name="message" :message="entry.message">
      <div
        class="feed-item"
        :class="`role-${feedRoleClass(String((entry.message as any)?.role || 'assistant'))}`"
      >
        <MemoryMessageParts
          :message="entry.message"
          :markdown-preview="markdownPreview"
          :show-branch="canBranch"
          :branch-disabled="branchDisabled"
          :branch-title="branchTitle"
          time-below
          @save="emit('saveMessage', $event)"
          @copy="emit('copyMessage', $event)"
          @branch="emit('branchMessage', $event)"
          @delete="emit('deleteMessage', $event)"
        />
      </div>
      </slot>
      <MemoryTurnGroup
        v-else
        :entry="entry"
        :network-retry="networkRetry?.userMessageId === entry.userMessage.id ? networkRetry : null"
        :compact="compact"
        :show-branch="canBranch"
        :branch-disabled="branchDisabled"
        :branch-title="branchTitle"
        :load-turn-details="loadTurnDetails"
        :markdown-preview="markdownPreview"
        @save="emit('saveMessage', $event)"
        @copy="emit('copyMessage', $event)"
        @branch="emit('branchMessage', $event)"
        @delete="emit('deleteMessage', $event)"
      />
      <MemoryLiveMessage
        v-for="response in ownedLiveResponses(entry)"
        :key="`live-${response.id}`"
        :live-message="response.text"
        :thinking-message="response.thinking_text"
        :activity-message="response.is_streaming ? activityMessage || '' : ''"
        :activity-blocks="response.activity_blocks"
        :streaming="response.is_streaming"
        :node-id="nodeId || ''"
        :graph-id="graphId || ''"
        :markdown-preview="markdownPreview"
        :word-wrap="wordWrap"
        @save-message="emit('saveMessage', $event)"
        @copy-message="emit('copyMessage', $event)"
      />
    </template>
    <MemoryLiveMessage
      v-for="response in liveOwnership.unowned"
      :key="`live-${response.id}`"
      :live-message="response.text"
      :thinking-message="response.thinking_text"
      :activity-message="response.is_streaming ? activityMessage || '' : ''"
      :activity-blocks="response.activity_blocks"
      :streaming="response.is_streaming"
      :node-id="nodeId || ''"
      :graph-id="graphId || ''"
      :markdown-preview="markdownPreview"
      :word-wrap="wordWrap"
      @save-message="emit('saveMessage', $event)"
      @copy-message="emit('copyMessage', $event)"
    />
    <MessageSelectionSendHost
      :container="scrollElement"
      :graph-id="graphId"
      :node-id="nodeId"
    />
</template>

<style scoped>
.virtual-feed-window { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.virtual-feed-row { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.feed-item { flex: 0 0 auto; min-width: 0; }
.feed-item :deep(.feed-message-content) { border: 1px solid var(--border-light); border-radius: 8px; background: var(--bg-secondary); }
.feed-item.role-user :deep(.feed-message-content) { border-left: 4px solid rgba(56, 189, 248, 0.65); }
.feed-item.role-assistant :deep(.feed-message-content) { border-left: 4px solid rgba(34, 197, 94, 0.65); }
.feed-item.role-progress :deep(.feed-message-content) { border-left: 4px solid rgba(56, 189, 248, 0.62); background: rgba(14, 116, 144, 0.1); }
.feed-item.role-system :deep(.feed-message-content) { border-left: 4px solid var(--border-light); }
.feed-item.role-commentary :deep(.feed-message-content) { border-left: 4px solid rgba(250, 204, 21, 0.68); }
.feed-item.role-metadata :deep(.feed-message-content) { border-left: 4px solid rgba(167, 139, 250, 0.72); background: rgba(76, 29, 149, 0.12); }
.feed-item.role-tool :deep(.feed-message-content) { border-left: 4px solid rgba(244, 114, 182, 0.68); }
</style>

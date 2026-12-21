<script setup lang="ts">
import type { MessageEnvelope } from '../api'
import type { ClipboardMessage } from '../messageClipboard'
import { onScopeDispose, ref } from 'vue'
import type { ConversationFeedContent } from './conversationFeedContent'
import type { ConversationDeletion } from '../composables/deleteConversationMessages'
import type { SessionScrollPosition } from '../composables/nodeSessionScrollPositions'
import { createDeferredHistoryRendering } from '../composables/deferredHistoryRendering'
import { useNodeSessionScroll } from '../composables/useNodeSessionScroll'
import MemoryMessageFeed from './MemoryMessageFeed.vue'
import MemoryTurnNavigation from './MemoryTurnNavigation.vue'

const props = defineProps<{
  content: ConversationFeedContent
  scrollPosition: SessionScrollPosition
  historyReady: boolean
}>()
const emit = defineEmits<{ save: [string]; copy: [ClipboardMessage]; branch: [MessageEnvelope]; delete: [ConversationDeletion] }>()
const feed = ref<HTMLElement | null>(null)
const messageFeed = ref<InstanceType<typeof MemoryMessageFeed> | null>(null)
const rendering = createDeferredHistoryRendering()
const { rememberPosition } = useNodeSessionScroll(feed, props.scrollPosition,
  () => props.historyReady, [() => props.content.messages, () => props.content.liveMessage,
    () => props.content.thinkingMessage, () => props.content.activityMessage, () => props.content.activityBlocks,
    () => props.content.responseState?.completed_responses, () => messageFeed.value?.virtualTotalSize], rendering.prepare)
onScopeDispose(rendering.dispose)
function scrollToBottom() {
  if (feed.value) {
    feed.value.scrollTop = feed.value.scrollHeight
    rememberPosition()
  }
}
defineExpose({ scrollToBottom })
</script>

<template>
  <div class="session-scroll-area">
    <div ref="feed" class="session-feed chat-appearance" @scroll.passive="rememberPosition">
      <slot />
      <MemoryMessageFeed ref="messageFeed" v-bind="content" :scroll-element="feed" :scroll-position="scrollPosition"
        @save-message="emit('save', $event)" @copy-message="emit('copy', $event)" @branch-message="emit('branch', $event)" @delete-message="emit('delete', $event)" />
    </div>
    <MemoryTurnNavigation v-if="feed && messageFeed?.turns.length" :container="feed" :turns="messageFeed.turns"
      :scroll-top="scrollPosition.top" :rendered-rows="messageFeed.virtualRows" :jump-to-virtual-turn="messageFeed.jumpToVirtualTurn" />
  </div>
</template>

<style scoped>
.session-scroll-area { display: flex; flex: 1; min-height: 0; min-width: 0; container-type: inline-size; isolation: isolate; contain: strict; }
.session-feed { flex: 1; min-height: 0; min-width: 0; overflow: auto; overflow-anchor: none; scrollbar-gutter: stable; padding: 8px 12px; display: flex; flex-direction: column; gap: 8px; isolation: isolate; }
/* Keep long offscreen turns in history/search without laying out and painting
   their descendants on every composer keystroke. Remember measured heights. */
.session-feed :deep([data-history-measured]) {
  content-visibility: auto;
  contain-intrinsic-block-size: auto var(--history-block-size);
}
</style>

<script setup lang="ts">
import { ref } from 'vue'
import type { MobileNode } from '../api'
import { useTouchLongPress } from '../composables/useTouchLongPress'
import VoiceCallButton from '../voice/VoiceCallButton.vue'
import ActionButton from '../components/ActionButton.vue'
import DangerButton from '../components/DangerButton.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import { t } from '../i18n'

const props = defineProps<{
  node: MobileNode
  graphId: string
  canOpenGit?: boolean
}>()

const emit = defineEmits<{
  (event: 'select', node: MobileNode): void
  (event: 'delete', node: MobileNode): void
  (event: 'trigger', node: MobileNode): void
  (event: 'duplicate', node: MobileNode): void
  (event: 'git', node: MobileNode): void
}>()

const detailsOpen = ref(false)

function canShowActions() {
  return !props.node.readonly || !!props.node.note || !!props.node.last_message || !!props.canOpenGit
}

const longPress = useTouchLongPress<MobileNode>({
  onLongPress() {
    if (canShowActions()) detailsOpen.value = true
  },
})

function onContextMenu(event: Event) {
  if (!canShowActions()) return
  event.preventDefault()
  detailsOpen.value = true
}

function nodeStateLabel(node: MobileNode) {
  const state = String(node.state || 'idle')
  if (state === 'working') return t('nodeUi.working')
  if (state === 'stop') return t('nodeUi.stopped')
  return t('nodeUi.idle')
}

function nodeStateClass(node: MobileNode) {
  const state = String(node.state || 'idle')
  if (state === 'working') return 'state-working'
  if (state === 'stop') return 'state-stop'
  return 'state-idle'
}

function selectNode(node: MobileNode) {
  if (longPress.consumeSuppressedClick()) return
  emit('select', node)
}

function deleteNode(node: MobileNode) {
  emit('delete', node)
}

function triggerNode(node: MobileNode) {
  emit('trigger', node)
}

function duplicateNode(node: MobileNode) {
  emit('duplicate', node)
}

</script>

<template>
  <div class="node-row">
    <button
      class="node-select"
      type="button"
      @click="selectNode(node)"
      @contextmenu="onContextMenu"
      @touchstart.passive="longPress.onTouchStart($event, node)"
      @touchmove.passive="longPress.onTouchMove($event)"
      @touchend="longPress.onTouchEnd"
      @touchcancel="longPress.onTouchCancel"
    >
      <span class="node-status" :class="nodeStateClass(node)"></span>
      <div class="row-body">
        <div class="row-main">{{ node.name || node.id }}</div>
        <div class="row-sub">{{ nodeStateLabel(node) }}</div>
      </div>
      <span v-if="node.has_unread_session" class="session-unread-dot" aria-hidden="true"></span>
      <span v-if="node.pending_count" class="pending-pill">{{ node.pending_count }}</span>
      <span class="row-arrow">›</span>
    </button>
    <ActionButton v-if="!node.readonly || node.note || node.last_message || canOpenGit" icon class="node-more"
      :aria-label="t('mobile.moreActions')" @click="detailsOpen = true">···</ActionButton>
    <VoiceCallButton :node-id="node.id" :graph-id="graphId" status-only />
    <MobileActionSheet v-if="detailsOpen" v-model:open="detailsOpen" :title="node.name || node.id">
      <p v-if="node.note" class="node-description">{{ node.note }}</p>
      <details v-if="node.last_message" class="node-output">
        <summary>{{ t('board.outputs') }}</summary>
        <p class="node-description">{{ node.last_message }}</p>
      </details>
      <ActionButton v-if="canOpenGit" block @click="detailsOpen = false; emit('git', node)">{{ t('git.openGitView') }}</ActionButton>
      <template v-if="!node.readonly">
        <ActionButton block @click="detailsOpen = false; triggerNode(node)">{{ t('board.trigger') }}</ActionButton>
        <ActionButton block @click="detailsOpen = false; duplicateNode(node)">{{ t('board.duplicate') }}</ActionButton>
        <DangerButton @click="detailsOpen = false; deleteNode(node)">{{ t('common.delete') }}</DangerButton>
      </template>
    </MobileActionSheet>
  </div>
</template>

<style scoped>
.node-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  width: 100%;
  border: 1px solid var(--border-light);
  border-radius: 12px;
  background: var(--bg-primary);
}
.node-select {
  display: flex;
  flex: 1;
  min-width: 0;
  min-height: 52px;
  align-items: center;
  gap: 10px;
  border: 0;
  background: transparent;
  border-radius: inherit;
  padding: 8px 12px;
  text-align: left;
}
.node-status { width: 8px; height: 8px; border-radius: 50%; flex: none; background: var(--text-tertiary); }
.node-status.state-working { background: var(--accent-green); }
.node-status.state-stop { background: var(--accent-red); }
.row-body { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.row-main { font-size: 14px; font-weight: 400; }
.row-sub { color: var(--text-secondary); font-size: 12px; }
.row-arrow { color: var(--text-tertiary); font-size: 22px; }
.session-unread-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; background: #3b82f6; }
.pending-pill { flex: none; border-radius: 16px; padding: 1px 7px; background: var(--bg-tertiary); color: var(--text-secondary); }
.node-row .node-more { width: 44px; min-width: 44px; height: 44px; margin-right: 4px; border-color: transparent; background: transparent; font-size: 21px; }
.node-row .node-more:hover, .node-select:hover { background: var(--bg-hover); }
.node-description { margin: 0; color: var(--text-secondary); overflow-wrap: anywhere; white-space: pre-wrap; }
.node-output { padding: 10px 12px; border-radius: 10px; background: var(--bg-secondary); }
.node-output summary { cursor: pointer; }
.node-output[open] summary { margin-bottom: 8px; }
</style>

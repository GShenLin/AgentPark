<script setup lang="ts">
import { computed, ref, watch, nextTick, useId, onScopeDispose } from 'vue'
import { queueTarget, queuedMessageText, type QueuedMessage } from '../queuedMessagesApi'
import { useQueuedMessages } from '../composables/useQueuedMessages'
import { skillSelectionPart } from '../skillMentions'

const props = defineProps<{ graphId: string; nodeId: string; sessionId?: string; refreshKey?: unknown }>()
const emit = defineEmits<{ openSession: [id: string] }>()
const { queue, error, busyId, act } = useQueuedMessages(
  () => queueTarget(props.graphId, props.nodeId, props.sessionId), () => props.refreshKey,
  id => emit('openSession', id),
)
const editing = ref<{ id: string; revision: number } | null>(null)
const editText = ref('')
const editor = ref<HTMLTextAreaElement | null>(null)
const menuId = ref('')
const collapsed = ref(false)
const contentId = useId()
const dragged = ref<QueuedMessage | null>(null)
const dropTarget = ref<{ id: string; position: 'before' | 'after' } | null>(null)
const sortable = computed(() => queue.value?.items.filter(item => item.delivery === 'queue') ?? [])
let openMenu: HTMLElement | null = null
function closeMenu() {
  if (openMenu?.matches(':popover-open')) openMenu.hidePopover()
  openMenu = null
  menuId.value = ''
}
onScopeDispose(closeMenu)
function toggleMenu(item: QueuedMessage, event: MouseEvent) {
  const trigger = event.currentTarget as HTMLElement
  const menu = trigger.parentElement!.querySelector<HTMLElement>('[popover]')!
  if (menu.matches(':popover-open')) return closeMenu()
  closeMenu()
  menu.showPopover()
  const anchor = trigger.getBoundingClientRect(), bounds = menu.getBoundingClientRect()
  menu.style.left = `${Math.max(8, Math.min(anchor.right - bounds.width, window.innerWidth - bounds.width - 8))}px`
  menu.style.top = `${Math.max(8, Math.min(anchor.top - bounds.height, window.innerHeight - bounds.height - 8))}px`
  openMenu = menu
  menuId.value = item.id
}
function resetDrag() { dragged.value = null; dropTarget.value = null }
function startDrag(event: DragEvent, item: QueuedMessage) {
  if (busyId.value || editing.value || item.delivery !== 'queue' || !event.dataTransfer) return event.preventDefault()
  closeMenu()
  dragged.value = item
  event.dataTransfer.effectAllowed = 'move'
  event.dataTransfer.setData('application/x-agentpark-queued-message', item.id)
}
function dragOver(event: DragEvent, item: QueuedMessage) {
  if (!dragged.value || dragged.value.id === item.id || item.delivery !== 'queue' || busyId.value) {
    dropTarget.value = null
    return
  }
  event.preventDefault()
  event.stopPropagation()
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'move'
  const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect()
  dropTarget.value = { id: item.id, position: event.clientY < bounds.top + bounds.height / 2 ? 'before' : 'after' }
}
function drop(event: DragEvent, item: QueuedMessage) {
  if (!dragged.value) return
  event.preventDefault()
  event.stopPropagation()
  dragOver(event, item)
  const source = dragged.value, destination = dropTarget.value
  resetDrag()
  if (source && destination) void act(source.id, { action: 'move', revision: source.revision,
    anchor_id: item.id, anchor_revision: item.revision, position: destination.position })
}
function step(item: QueuedMessage, direction: -1 | 1) {
  const anchor = sortable.value[sortable.value.findIndex(row => row.id === item.id) + direction]
  if (anchor) void act(item.id, { action: 'move', revision: item.revision, anchor_id: anchor.id,
    anchor_revision: anchor.revision, position: direction < 0 ? 'before' : 'after' })
}
function sendInNewSession(item: QueuedMessage) {
  closeMenu()
  void act(item.id, { action: 'new_session', revision: item.revision })
}
const sendLabel = computed(() => queue.value?.capability.mode === 'interrupt' ? '中断并发送' : '立即发送')
const unavailable = computed(() => queue.value?.capability.mode === 'unsupported')
watch(() => [props.graphId, props.nodeId, props.sessionId], () => {
  editing.value = null; closeMenu(); resetDrag(); collapsed.value = false
})

function toggleCollapsed() {
  collapsed.value = !collapsed.value
  closeMenu()
}

function resources(item: QueuedMessage): string[] {
  return item.message.parts.flatMap(part => part.type === 'resource' ? [part.resource.name || part.resource.uri] : [])
}
const selectedSkills = (item: QueuedMessage) => item.message.parts.flatMap(skillSelectionPart)
async function edit(item: QueuedMessage) {
  editing.value = { id: item.id, revision: item.revision }
  editText.value = queuedMessageText(item)
  closeMenu()
  await nextTick()
  editor.value?.focus()
}
async function save() {
  const current = editing.value
  if (current && await act(current.id, { action: 'edit', revision: current.revision, text: editText.value })) editing.value = null
}
const editingStillQueued = computed(() => queue.value?.items.some(item => item.id === editing.value?.id && item.delivery === 'queue'))
</script>

<template>
  <section v-if="queue?.items.length || error || editing" class="queued-messages" aria-label="待发送消息">
    <div v-if="queue?.items.length || editing" class="queue-caption">
      <span class="queue-count">待发送 {{ queue?.items.length || 0 }}</span>
      <span v-if="queue?.state === 'working'" class="queue-state">{{ sessionId ? '当前会话结束本轮后依次发送' : '当前任务结束后依次发送' }}</span>
      <span v-else-if="queue?.state === 'stop'" class="queue-state">智能体已暂停</span>
      <span v-else class="queue-state">等待开始</span>
      <button type="button" class="queue-toggle" :aria-expanded="!collapsed" :aria-controls="contentId"
        :aria-label="collapsed ? '展开待发送消息' : '收起待发送消息'" :title="collapsed ? '展开' : '收起'"
        @click="toggleCollapsed">
        <svg viewBox="0 0 20 20" aria-hidden="true"><path :d="collapsed ? 'M5 12l5-5 5 5' : 'M5 8l5 5 5-5'" /></svg>
      </button>
    </div>
    <div v-show="!collapsed" :id="contentId" class="queue-content">
    <ul v-if="queue?.items.length" class="queue-list">
      <li v-for="item in queue.items" :key="item.id" class="queue-row" :data-queue-id="item.id"
        :class="{ 'is-dragging': dragged?.id === item.id, 'drop-before': dropTarget?.id === item.id && dropTarget.position === 'before',
          'drop-after': dropTarget?.id === item.id && dropTarget.position === 'after' }"
        @dragover="dragOver($event, item)" @drop="drop($event, item)">
        <button type="button" class="queue-drag-handle" draggable="true" aria-label="调整待发送消息顺序"
          title="拖动调整顺序，或按 Alt + ↑ / ↓" :disabled="!!busyId || !!editing || item.delivery !== 'queue' || sortable.length < 2"
          @dragstart.stop="startDrag($event, item)" @dragend.stop="resetDrag"
          @keydown.alt.up.prevent="step(item, -1)" @keydown.alt.down.prevent="step(item, 1)">
          <svg class="queue-mark" viewBox="0 0 20 20" aria-hidden="true"><path d="M4 3v10a2 2 0 0 0 2 2h9m-3-3 3 3-3 3M8 4h7M8 8h5" /></svg>
        </button>
        <div class="queue-copy" :title="queuedMessageText(item)">
          <span class="queue-text">{{ queuedMessageText(item) || '附件消息' }}</span>
          <span v-if="resources(item).length" class="queue-resources">{{ resources(item).join('、') }}</span>
          <span v-if="selectedSkills(item).length" class="queue-resources">{{ selectedSkills(item).map(name => `@${name}`).join(' · ') }}</span>
        </div>
        <span v-if="item.delivery === 'immediate'" class="queue-delivering" role="status">等待接收…</span>
        <div v-else class="queue-actions">
          <button type="button" class="send-now" :disabled="!!busyId || unavailable"
            :title="queue.capability.description"
            @click="act(item.id, { action: 'send_now', revision: item.revision })">
            <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M4 4v4a3 3 0 0 0 3 3h9m-4-4 4 4-4 4" /></svg>{{ sendLabel }}
          </button>
          <button type="button" :disabled="!!busyId" aria-label="删除待发送消息" title="删除"
            @click="act(item.id, { action: 'delete', revision: item.revision })">
            <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M3 5h14M8 3h4M5 5l1 12h8l1-12M8 8v6m4-6v6" /></svg>
          </button>
          <div class="queue-more">
            <button type="button" :disabled="!!busyId" aria-label="更多消息操作" :aria-controls="`${contentId}-${item.id}`"
              :aria-expanded="menuId === item.id" @click="toggleMenu(item, $event)">···</button>
            <div :id="`${contentId}-${item.id}`" popover class="queue-menu" role="group" aria-label="消息操作"
              @toggle="($event as ToggleEvent).newState === 'closed' && menuId === item.id && (menuId = '')">
              <button type="button" :disabled="!!busyId" @click="edit(item)">编辑消息</button>
              <button v-if="queue.can_start_session" type="button" :disabled="!!busyId || queue.state === 'stop'"
                @click="sendInNewSession(item)">转为新会话发送</button>
            </div>
          </div>
        </div>
      </li>
    </ul>
    <div v-if="editing" class="queue-editor" role="group" aria-label="编辑待发送消息">
      <label for="queued-message-editor">编辑待发送消息<span>附件将保留</span></label>
      <textarea id="queued-message-editor" ref="editor" v-model="editText" rows="3" @keydown.esc="editing = null" @keydown.ctrl.enter.prevent="save" />
      <p v-if="!editingStillQueued" role="status">这条消息已交付或删除。你的编辑内容仍保留在这里，可复制后重新发送。</p>
      <div><button type="button" @click="editing = null">取消</button><button type="button" :disabled="!!busyId || !editingStillQueued" @click="save">保存</button></div>
    </div>
    <p v-if="unavailable && queue?.items.length" class="queue-note">{{ queue?.capability.description }}</p>
    </div>
    <p v-if="error" class="queue-error" role="alert">{{ error }}</p>
  </section>
</template>

<style scoped>
.queued-messages { display: flex; flex-direction: column; width: 100%; min-width: 0; box-sizing: border-box; margin-bottom: 8px; border: 1px solid var(--border-color, #e5e7eb); border-radius: 18px; background: var(--bg-primary, #fff); color: var(--text-primary, #202123); }
.queue-caption { display: flex; align-items: center; gap: 12px; padding: 6px 12px 4px 16px; font-size: 12px; color: var(--text-secondary, #71717a); }
.queue-count { flex-shrink: 0; }
.queue-state { flex: 1; min-width: 0; opacity: .8; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.queue-toggle { flex-shrink: 0; min-height: 24px; min-width: 24px; padding: 2px; }
.queue-content { min-height: 0; }
.queue-list { list-style: none; padding: 4px 8px 8px; margin: 0; min-height: 0; max-height: min(30dvh, 300px); overflow-y: auto; }
.queue-row { display: flex; align-items: center; gap: 10px; min-height: 44px; padding: 3px 8px; }
svg { width: 18px; height: 18px; fill: none; stroke: currentColor; stroke-width: 1.4; stroke-linecap: round; stroke-linejoin: round; flex-shrink: 0; }
.queue-mark { color: var(--text-secondary, #909399); opacity: .7; }
.queue-drag-handle { min-width: 18px; width: 18px; padding: 0; flex: none; cursor: grab; }
.queue-drag-handle:active { cursor: grabbing; }
.queue-row.is-dragging { opacity: .45; }
.queue-row.drop-before { box-shadow: inset 0 2px var(--accent-color, #3b82f6); }
.queue-row.drop-after { box-shadow: inset 0 -2px var(--accent-color, #3b82f6); }
.queue-copy { flex: 1; min-width: 0; }
.queue-text, .queue-resources { display: block; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.queue-text { font-size: 14px; line-height: 1.6; }
.queue-resources { font-size: 11px; color: var(--text-secondary, #71717a); }
.queue-actions { display: flex; align-items: center; gap: 2px; flex-shrink: 0; }
button { display: inline-flex; align-items: center; justify-content: center; gap: 5px; min-height: 32px; min-width: 32px; padding: 4px 6px; background: transparent; border: 0; border-radius: 6px; color: var(--text-secondary, #71717a); cursor: pointer; font: inherit; font-size: 12px; white-space: nowrap; }
button:hover:not(:disabled) { background: var(--bg-secondary, #f4f4f5); color: var(--text-primary, #202123); }
button:focus-visible, textarea:focus-visible { outline: 2px solid var(--accent-color, #3b82f6); outline-offset: 2px; }
button:disabled { opacity: .45; cursor: not-allowed; }
.queue-more { position: relative; }
.queue-menu { position: fixed; inset: auto; margin: 0; padding: 4px; background: var(--bg-primary, #fff); border: 1px solid var(--border-color, #e5e7eb); border-radius: 8px; box-shadow: 0 4px 12px #0002; }
.queue-menu:popover-open { display: flex; flex-direction: column; }
.queue-menu button { justify-content: flex-start; }
.queue-delivering, .queue-note { color: var(--text-secondary, #71717a); font-size: 12px; }
.queue-editor { flex-shrink: 0; padding: 10px 16px; border-top: 1px solid var(--border-color, #e5e7eb); }
.queue-editor label { display: flex; justify-content: space-between; font-size: 12px; margin-bottom: 6px; }
.queue-editor label span { color: var(--text-secondary, #71717a); }
.queue-editor textarea { display: block; box-sizing: border-box; width: 100%; resize: vertical; min-height: 70px; font: inherit; color: inherit; background: transparent; border: 1px solid var(--border-color, #e5e7eb); border-radius: 8px; padding: 8px; }
.queue-editor > div { display: flex; justify-content: flex-end; gap: 8px; padding-top: 6px; }
.queue-editor p, .queue-error, .queue-note { margin: 8px 16px; font-size: 12px; overflow-wrap: anywhere; }
.queue-error { color: var(--danger-color, #dc2626); }
@media (max-width: 480px) { .queue-row { gap: 6px; padding-inline: 2px; } .queue-caption { gap: 8px; } button { min-height: 38px; } .send-now { font-size: 11px; gap: 2px; } .send-now svg { display: none; } }
</style>

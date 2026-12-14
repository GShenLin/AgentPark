<script setup lang="ts">
import { onScopeDispose } from 'vue'
import { chatTimestamp, chatTitle, type ChatDirectory, type ChatInbox } from '../../deviceChatApi'
import DeviceChatAvatar from './DeviceChatAvatar.vue'

defineProps<{ item: ChatInbox['rooms'][number]; directory: ChatDirectory | null; current: boolean }>()
const emit = defineEmits<{
  select: []
  actions: [anchor: { trigger: HTMLButtonElement; x: number; y: number }]
}>()

let press: { id: number; x: number; y: number; timer: ReturnType<typeof setTimeout> } | undefined
let suppressClick = false

function cancelPress() {
  clearTimeout(press?.timer)
  press = undefined
}

function startPress(event: PointerEvent) {
  if (!event.isPrimary) return
  suppressClick = false
  if (event.pointerType !== 'touch') return
  cancelPress()
  const { pointerId: id, clientX: x, clientY: y } = event
  const trigger = event.currentTarget as HTMLButtonElement
  const timer = setTimeout(() => {
    press = undefined
    suppressClick = true
    emit('actions', { trigger, x, y })
  }, 500)
  press = { id, x, y, timer }
}

function movePress(event: PointerEvent) {
  if (press?.id === event.pointerId && Math.hypot(event.clientX - press.x, event.clientY - press.y) > 10) cancelPress()
}

function endPress(event: PointerEvent) {
  if (press?.id === event.pointerId) cancelPress()
}

function select(event: MouseEvent) {
  if (suppressClick && event.detail !== 0) {
    suppressClick = false
    return
  }
  emit('select')
}

function openActions(event: MouseEvent | KeyboardEvent) {
  if (event.type === 'contextmenu' && (press || suppressClick || ('pointerType' in event && event.pointerType === 'touch'))) return
  const trigger = event.currentTarget as HTMLButtonElement
  if ('clientX' in event && (event.clientX || event.clientY)) {
    emit('actions', { trigger, x: event.clientX, y: event.clientY })
  } else {
    const { left, bottom } = trigger.getBoundingClientRect()
    emit('actions', { trigger, x: left, y: bottom })
  }
}

onScopeDispose(cancelPress)
</script>

<template>
  <button class="device-chat-room-row" type="button" :aria-current="current || undefined"
    :title="chatTitle(directory, item.room)" @click="select"
    @contextmenu.prevent="openActions" @keydown.shift.f10.prevent="openActions" @keydown.context-menu.prevent="openActions"
    @pointerdown="startPress" @pointermove="movePress" @pointerup="endPress" @pointercancel="endPress" @lostpointercapture="endPress">
    <DeviceChatAvatar class="device-chat-room-avatar" :group="!!item.room.owner_key"
      :avatar="directory?.avatars?.[item.room.members.find(id => id !== directory?.me) ?? '']" />
    <span class="device-chat-room-title">{{ chatTitle(directory, item.room) }}</span>
    <time v-if="item.latest" :datetime="new Date(item.latest.received).toISOString()"
      :title="new Date(item.latest.received).toLocaleString()">{{ chatTimestamp(item.latest.received) }}</time>
    <small>{{ item.latest?.recalled ? '消息已撤回' : item.latest?.text || (item.latest?.attachments ? `[附件 ${item.latest.attachments}]` : '暂无消息') }}</small>
    <span v-if="item.unread" class="device-chat-unread" :aria-label="`${item.unread} 条未读`">{{ item.unread > 99 ? '99+' : item.unread }}</span>
  </button>
</template>

<style scoped>
.device-chat-room-row {
  display: grid; grid-template-columns: auto minmax(0, 1fr) auto; gap: 3px 8px; align-items: center;
  min-width: 0; min-height: 44px; padding: 9px; border: 1px solid transparent; border-radius: 10px;
  background: transparent; color: var(--text-primary); cursor: pointer; text-align: start;
  touch-action: pan-y pinch-zoom; user-select: none; -webkit-touch-callout: none;
}
.device-chat-room-row:hover { background: var(--bg-hover); }
.device-chat-room-row[aria-current=true] { background: var(--accent-blue-soft); border-color: var(--border-light); }
.device-chat-room-row:focus-visible { outline: 2px solid var(--ui-control-focus); outline-offset: -2px; }
.device-chat-room-avatar { grid-area: 1 / 1 / 3; --device-avatar-size: 32px; }
.device-chat-room-title { grid-area: 1 / 2; font-size: 14px; font-weight: 650; }
.device-chat-room-row small, .device-chat-room-row time { color: var(--text-secondary); font-size: 12px; }
.device-chat-room-row time { grid-area: 1 / 3; font-size: 11px; }
.device-chat-room-title, .device-chat-room-row small { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.device-chat-room-row small { grid-area: 2 / 2; }
.device-chat-unread {
  grid-area: 2 / 3; justify-self: end; min-width: 16px; padding: 1px 4px; border-radius: 8px;
  background: var(--accent-blue-soft); color: var(--text-accent); font-size: 10px; text-align: center;
}
</style>

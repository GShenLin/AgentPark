<script setup lang="ts">
import { androidConversationNotice, supportsAndroidConversationNotices } from '../../mobile/androidNotifications'
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onMounted, onScopeDispose, ref, shallowRef } from 'vue'
import { getActiveApiBase } from '../../api'
import { chatTitle, DeviceChatUnavailableError, deviceChatApi, type ChatActivity, type ChatDirectory, type ChatInbox, type ChatRoom } from '../../deviceChatApi'
import ActionButton from '../ActionButton.vue'
import ConversationWindow from '../ConversationWindow.vue'
import ConversationHeader from '../ConversationHeader.vue'
import DeviceChatConversation from './DeviceChatConversation.vue'
import DeviceChatRoomMenu from './DeviceChatRoomMenu.vue'
import DeviceChatRoomRow from './DeviceChatRoomRow.vue'
import DeviceChatRoomSettings from './DeviceChatRoomSettings.vue'

const props = defineProps<{ iconOnly?: boolean }>()

let base = getActiveApiBase()
let controller = new AbortController()
const notifyRooms = props.iconOnly && supportsAndroidConversationNotices()
let roomActivity: Map<string, number> | undefined
let api = deviceChatApi(base, controller.signal, notifyRooms)
const open = ref(false)
const compact = ref(false)
const selected = ref<string | null>(null)
const managingGroup = ref(false)
type RoomAnchor = { trigger: HTMLButtonElement; x: number; y: number }
const roomActions = shallowRef<{ room: ChatRoom; anchor: RoomAnchor } | null>(null)
const creating = ref(false)
const showDirectory = computed(() => !compact.value || (!selected.value && !creating.value))
const directory = ref<ChatDirectory | null>(null)
const listing = ref<ChatInbox | null>(null)
const older = ref<ChatInbox['rooms']>([])
const next = ref<string | null>(null)
const unread = ref(0)
const recentArrival = ref(false)
const paging = ref(false)
const error = ref('')
let unavailable = false
let selectOnLoad = false
let dialogRevision = 0
let directoryRevision = 0
let activityRevision = 0
let appliedActivityRevision = 0
let latestReceived: number | undefined
let polling: typeof api | undefined
let timer: ReturnType<typeof setTimeout>
let compactQuery: MediaQueryList | undefined
let arrivalTimer: ReturnType<typeof setTimeout>
const visibleRooms = computed(() => {
  const rows = new Map<string, ChatInbox['rooms'][number]>()
  for (const row of [...(listing.value?.rooms || []), ...older.value]) {
    if (!rows.has(row.room.id)) rows.set(row.room.id, row)
  }
  return [...rows.values()]
})

function report(e: unknown) {
  if (controller.signal.aborted) return
  unavailable = e instanceof DeviceChatUnavailableError
  error.value = e instanceof Error ? e.message : String(e)
}

function applyActivity(result: ChatActivity, request: number) {
  if (request < appliedActivityRevision) return
  appliedActivityRevision = request
  unavailable = false
  unread.value = result.unread
  if (notifyRooms && result.unread_rooms) {
    const next = new Map(result.unread_rooms.map(room => [room.id, room.latest]))
    if (roomActivity) {
      for (const room of result.unread_rooms) {
        const reading = document.visibilityState === 'visible' && open.value && !creating.value && selected.value === room.id
        if (!reading && room.latest > (roomActivity.get(room.id) ?? 0))
          androidConversationNotice({ kind: 'room', room: room.id, unread: room.count })
      }
      for (const room of roomActivity.keys()) {
        if (!next.has(room)) androidConversationNotice({ kind: 'room', room, unread: 0 })
      }
    }
    roomActivity = next
  }
  if (props.iconOnly || result.latest_received === undefined) return
  if (latestReceived !== undefined && result.latest_received > latestReceived) {
    recentArrival.value = true
    clearTimeout(arrivalTimer)
    arrivalTimer = setTimeout(() => { recentArrival.value = false }, 4200)
  }
  latestReceived = result.latest_received
}

async function load(before?: string) {
  if (before && paging.value) return
  const revision = dialogRevision
  const directoryRequest = before ? directoryRevision : ++directoryRevision
  const activityRequest = ++activityRevision
  if (before) paging.value = true
  try {
    const [result, devices] = await Promise.all([api.inbox(before), before ? null : api.directory()])
    if (revision !== dialogRevision || !open.value) return
    if (before) {
      older.value = [...older.value, ...result.rooms]
      next.value = result.next_before
    } else {
      if (directoryRequest === directoryRevision) directory.value = devices
      listing.value = result
      applyActivity(result, activityRequest)
      if (selectOnLoad) {
        selectOnLoad = false
        const recent = result.rooms.find(item => item.unread) || result.rooms[0]
        if (!compact.value && recent) enterRoom(recent.room.id)
      }
    }
    error.value = ''
  } catch (e) {
    if (revision === dialogRevision) report(e)
  } finally { if (before && revision === dialogRevision) paging.value = false }
}

function enterRoom(id: string, manageGroup = false) {
  selectOnLoad = false
  creating.value = false
  managingGroup.value = manageGroup
  selected.value = id
}

function showInbox() {
  if (open.value) return
  dialogRevision += 1
  selectOnLoad = true
  error.value = ''
  open.value = true
  void load()
}

function startCreating() {
  selectOnLoad = false
  creating.value = true
}

function roomCreated(id: string) {
  enterRoom(id)
  void load()
}

function roomDeleted(id: string) {
  // In-flight list/pagination responses may still contain the deleted conversation.
  dialogRevision += 1
  if (selected.value === id) selected.value = null
  if (listing.value) listing.value = { ...listing.value, rooms: listing.value.rooms.filter(item => item.room.id !== id) }
  older.value = []
  next.value = null
  paging.value = false
  void load()
}

function closeRoomActions() {
  const trigger = roomActions.value?.anchor.trigger
  roomActions.value = null
  trigger?.focus({ preventScroll: true })
}

async function deleteRoom(id: string) {
  const revision = dialogRevision
  const result = await api.deleteRoom(id)
  if (revision === dialogRevision && open.value) roomDeleted(result.id)
}

async function poll() {
  clearTimeout(timer)
  if (controller.signal.aborted || polling === api) return
  const hidden = typeof document !== 'undefined' && (document.hidden === true || document.visibilityState === 'hidden')
  if (hidden) return
  const source = api
  const revision = dialogRevision
  polling = source
  try {
    if (open.value) await load()
    else {
      const request = ++activityRevision
      const result = await source.unread()
      if (source === api && revision === dialogRevision) applyActivity(result, request)
    }
  } catch (e) {
    if (source === api && revision === dialogRevision) report(e)
  } finally {
    if (polling === source) {
      polling = undefined
      const stillHidden = typeof document !== 'undefined' && (document.hidden === true || document.visibilityState === 'hidden')
      if (!controller.signal.aborted && !stillHidden) {
        timer = setTimeout(poll, unavailable ? 10000 : 2000)
      }
    }
  }
}

function close() {
  dialogRevision += 1
  open.value = false
  roomActions.value = null
  selected.value = null
  creating.value = false
  directory.value = null
  listing.value = null
  older.value = []
  next.value = null
  paging.value = false
}

function returnFromDialog() {
  if (!compact.value) { close(); return }
  if (roomActions.value) closeRoomActions()
  else if (creating.value) creating.value = false
  else if (managingGroup.value) managingGroup.value = false
  else if (selected.value) { selected.value = null; void load() }
  else close()
}

function syncLayout(query: MediaQueryListEvent | MediaQueryList) {
  compact.value = query.matches
}

function refreshWhenVisible() {
  if (document.visibilityState === 'visible') void poll()
}

function connectionChanged() {
  const target = getActiveApiBase()
  if (target === base) return
  close()
  base = target
  controller.abort()
  controller = new AbortController()
  roomActivity = undefined
  api = deviceChatApi(base, controller.signal, notifyRooms)
  unread.value = 0
  latestReceived = undefined
  recentArrival.value = false
  unavailable = false
  clearTimeout(arrivalTimer)
  void poll()
}

onMounted(() => {
  compactQuery = window.matchMedia('(max-width: 760px)')
  syncLayout(compactQuery)
  if (notifyRooms) {
    const url = new URL(window.location.href)
    const room = url.searchParams.get('mobile_room')
    if (room) {
      url.searchParams.delete('mobile_room')
      window.history.replaceState(window.history.state, '', url)
      showInbox()
      enterRoom(room)
    }
  }
  compactQuery.addEventListener('change', syncLayout)
  window.addEventListener('focus', poll)
  document.addEventListener('visibilitychange', refreshWhenVisible)
  window.addEventListener('agentpark:api-base-changed', connectionChanged)
  window.addEventListener('storage', connectionChanged)
  void poll()
})
onScopeDispose(() => {
  compactQuery?.removeEventListener('change', syncLayout)
  window.removeEventListener('focus', poll)
  document.removeEventListener('visibilitychange', refreshWhenVisible)
  window.removeEventListener('agentpark:api-base-changed', connectionChanged)
  window.removeEventListener('storage', connectionChanged)
  controller.abort()
  clearTimeout(timer)
  clearTimeout(arrivalTimer)
})
</script>

<template>
  <ActionButton :compact="!iconOnly" class="device-chat-launch" :class="{ 'device-chat-attention': !iconOnly && (unread || recentArrival), 'icon-only': iconOnly }"
    :aria-label="unread ? `设备消息，${unread} 条未读` : '设备消息'" @click="showInbox">
    <span class="device-chat-launch-label">
      <span class="device-chat-launch-icon" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <rect x="3" y="5" width="18" height="14" rx="3" /><path d="m4 7 8 6 8-6" />
        </svg>
        <span v-if="iconOnly && unread" class="device-chat-launch-dot" />
      </span>
      <span v-if="!iconOnly">设备消息</span>
      <span v-if="!iconOnly && unread" class="device-chat-launch-count" aria-hidden="true">{{ unread > 99 ? '99+' : unread }}</span>
    </span>
  </ActionButton>
  <ConversationWindow v-if="open" size="utility" class="device-chat-window" :class="{ 'is-compact': compact }" label="设备消息" @close="returnFromDialog">
    <ConversationHeader v-if="showDirectory" class="device-chat-header" title="设备会话" close-label="关闭设备消息" @close="close">
      <ActionButton compact :disabled="creating || !directory" @click="startCreating">＋ 发起聊天</ActionButton>
    </ConversationHeader>
    <div class="device-chat-layout" :class="{ 'is-compact': compact }">
      <nav v-show="showDirectory" class="device-chat-room-list" aria-label="设备会话列表">
        <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
        <p v-else-if="!listing">正在加载…</p>
        <p v-else-if="!visibleRooms.length">{{ compact ? '暂无会话。点击「发起聊天」，选择要联系的设备。' : '暂无会话。' }}</p>
        <DeviceChatRoomRow v-for="item in visibleRooms" :key="item.room.id" :item="item" :directory="directory"
          :current="!creating && selected === item.room.id" @select="enterRoom(item.room.id)"
          @actions="roomActions = { room: item.room, anchor: $event }" />
        <ActionButton v-if="older.length ? next : listing?.next_before" compact :disabled="paging"
          @click="load((older.length ? next : listing?.next_before) || undefined)">更多会话</ActionButton>
      </nav>
      <DeviceChatConversation v-if="selected" v-show="!creating" :key="selected" :room-id="selected"
        v-model:managing-group="managingGroup" :active="!creating" :directory="directory" :compact="compact"
        @back-to-list="selected = null; load()" @read="load()" @close="close" />
      <section v-if="creating" class="device-chat-detail">
        <ConversationHeader class="device-chat-header" title="发起聊天" :closable="compact" close-label="关闭设备消息" @close="close" />
        <DeviceChatRoomSettings :directory="directory" @saved="roomCreated" @cancel="creating = false" />
      </section>
      <div v-else-if="!selected && !compact" class="device-chat-detail device-chat-empty">
        <p v-if="listing">{{ visibleRooms.length ? '从左侧选择会话。' : '点击「发起聊天」，选择要联系的设备。' }}</p>
      </div>
    </div>
    <DeviceChatRoomMenu v-if="roomActions" :key="roomActions.room.id" :anchor="roomActions.anchor"
      :title="chatTitle(directory, roomActions.room)" :can-manage="roomActions.room.can_manage"
      :delete-room="() => deleteRoom(roomActions!.room.id)" @close="closeRoomActions"
      @manage="enterRoom(roomActions.room.id, true); closeRoomActions()" />
  </ConversationWindow>
</template>

<style scoped>
.device-chat-launch.action-button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: max(32px, var(--ui-control-height-compact, 32px));
  padding-inline: 12px;
}
.device-chat-launch.action-button.icon-only {
  position: relative;
  width: 44px;
  min-height: 44px;
  padding: 0;
  border-color: transparent;
  background: transparent;
}
.device-chat-launch.action-button.icon-only:hover { background: var(--bg-hover); }
.device-chat-launch-label {
  display: inline-flex; align-items: center; gap: 7px; white-space: nowrap;
  font-size: var(--desktop-body-size); font-weight: 400; line-height: 1.3;
}
.device-chat-launch-icon { position: relative; display: grid; width: 19px; height: 19px; flex: none; place-items: center; border-radius: 5px; }
.device-chat-launch-icon svg { width: 17px; height: 17px; }
.device-chat-launch-dot {
  position: absolute; inset-block-start: -2px; inset-inline-end: -4px; width: 9px; height: 9px;
  border-radius: 50%; background: #e33a3f; box-shadow: 0 0 0 1px var(--bg-primary);
}
.device-chat-attention .device-chat-launch-icon {
  color: #fff; background: #c62846;
  animation: device-chat-unread-pulse 1.2s ease-in-out infinite;
}
.device-chat-launch-count { border-radius: 9px; padding: 1px 5px; color: #fff; background: #af2441; font-size: 11px; font-weight: 700; }
@keyframes device-chat-unread-pulse {
  50% { opacity: .4; transform: scale(.86); }
  0%, 100% { box-shadow: 0 0 0 3px #db3e633b; }
}
@media (prefers-reduced-motion: reduce) {
  .device-chat-attention .device-chat-launch-icon { animation: none; }
}
:global(#app .conversation-window.is-floating.device-chat-window:not(.is-compact)) {
  --device-chat-top: max(32px, calc(env(titlebar-area-height, 0px) + 16px));
  inset: var(--device-chat-top) 0 32px;
  width: min(900px, calc(100vw - 80px));
  height: min(620px, calc(100dvh - var(--device-chat-top) - 32px));
}
.device-chat-layout { display: flex; flex: 1; min-height: 0; }
.device-chat-room-list { flex: 0 0 clamp(210px, 27%, 248px); min-width: 0; box-sizing: border-box; overflow: auto;
  display: grid; align-content: start; gap: 7px; padding: 12px; border-inline-end: 1px solid var(--border-light);
  background: var(--bg-secondary, var(--bg-primary)); }
.device-chat-detail { flex: 1; min-width: 0; min-height: 0; display: flex; flex-direction: column; }
.device-chat-empty { align-items: center; justify-content: center; padding: 16px; color: var(--text-secondary); }
:global(#app .conversation-window.device-chat-window.is-floating.is-compact) {
  --device-chat-edge: min(12px, env(titlebar-area-height, 0px));
  inset: calc(env(titlebar-area-height, 0px) + var(--device-chat-edge)) var(--device-chat-edge) var(--device-chat-edge);
  margin: 0; transform: none; width: auto; height: auto; max-height: none;
  border-width: 0; border-radius: var(--device-chat-edge);
}
.is-compact .device-chat-room-list { flex: 1; border-inline-end: 0; }
.is-compact .device-chat-room-list button { min-height: 44px; }
</style>

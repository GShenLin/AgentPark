<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onScopeDispose, ref } from 'vue'
import { chatName, deviceChatApi, MAX_CHAT_TARGETS, type ChatDirectory, type ChatRoom } from '../../deviceChatApi'
import ActionButton from '../ActionButton.vue'

const props = defineProps<{ directory: ChatDirectory | null; room?: ChatRoom }>()
const emit = defineEmits<{ saved: [id: string]; cancel: [] }>()
const controller = new AbortController()
const api = deviceChatApi(undefined, controller.signal)
const initial = (props.room?.members ?? []).filter(id => id !== props.directory?.me)
const revision = props.room?.revision
const originalName = props.room?.name ?? ''
const selected = ref(initial.slice())
const name = ref(originalName)
const busy = ref(false)
const error = ref('')
const editable = !props.room || props.room.can_manage
const changed = computed(() => selected.value.length !== initial.length || initial.some(id => !selected.value.includes(id)))
const devices = computed(() => {
  const available = props.directory?.devices ?? []
  return [...available, ...initial.filter(id => !available.some(device => device.peer_id === id))
    .map(id => ({ peer_id: id, name: `${chatName(props.directory, id)}（不在当前目录）`, online: false }))]
})
const canSave = computed(() => editable && !busy.value && selected.value.length > 0 && (
  props.room ? (changed.value ? props.directory?.ready : name.value.trim() !== originalName) : props.directory?.ready
))

async function save() {
  if (!canSave.value) return
  busy.value = true
  error.value = ''
  try {
    if (props.room && revision !== undefined) {
      const { room } = await api.updateGroup(props.room.id, revision, selected.value, name.value.trim())
      emit('saved', room.id)
    } else {
      emit('saved', (await api.openRoom(selected.value)).id)
    }
  } catch (e) {
    if (!controller.signal.aborted) error.value = e instanceof Error ? e.message : String(e)
  } finally { busy.value = false }
}

onScopeDispose(() => controller.abort())
</script>

<template>
  <form class="device-chat-room-settings" @submit.prevent="save">
    <label v-if="room?.can_manage">群聊名称（仅本机） <input v-model="name" maxlength="100" :disabled="busy" /></label>
    <fieldset :disabled="busy || !directory?.ready">
      <legend>{{ room ? '会话设备' : '选择目标设备' }}</legend>
      <template v-if="editable">
        <p v-if="!directory" role="status">正在加载可聊天的设备…</p>
        <p v-else-if="!directory.ready" role="status">暂时无法选择设备。请在「设备互联」确认本机已连接授权服务器。若已连接，请让设备中心管理员确认是否已开通设备消息。</p>
        <p v-else-if="!devices.length" role="status">暂无其他可聊天的设备。请确认对方已获准接入同一设备中心，并用支持设备消息的 AgentPark 上线过。</p>
        <p v-else-if="!room">选一台开始私聊，选多台创建群聊。离线设备也可选择。</p>
        <label v-for="device in devices" :key="device.peer_id" class="device-chat-device-option" :title="device.peer_id">
          <input v-model="selected" class="device-chat-device-checkbox" type="checkbox" :value="device.peer_id"
            :disabled="selected.length >= MAX_CHAT_TARGETS && !selected.includes(device.peer_id)" />
          <span class="device-chat-device-name">{{ device.name }}</span>
          <span class="device-chat-device-status" :class="{ 'is-online': device.online }">{{ device.online ? '在线' : '离线' }}</span>
        </label>
      </template>
      <template v-else>
        <ul><li v-for="id in initial" :key="id">{{ chatName(directory, id) }}</li></ul>
        <p>{{ room?.owner_key ? '只有群主可以调整群成员。' : '要联系其他设备，请点击「发起聊天」。' }}</p>
      </template>
    </fieldset>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
    <div class="device-chat-settings-actions">
      <ActionButton v-if="editable" compact variant="primary" type="submit" :disabled="!canSave">{{ busy ? '保存中…' : room ? '保存设置' : '打开会话' }}</ActionButton>
      <ActionButton compact :disabled="busy" @click="emit('cancel')">返回</ActionButton>
    </div>
  </form>
</template>

<style scoped>
.device-chat-room-settings { min-width: 0; overflow-y: auto; padding: 12px 16px; font-size: var(--desktop-body-size, 14px); line-height: 1.45; }
.device-chat-room-settings > label { display: grid; gap: 6px; margin-bottom: 12px; color: var(--text-secondary); font-size: var(--desktop-control-size, 13px); }
.device-chat-room-settings > label input { width: 100%; box-sizing: border-box; }
.device-chat-room-settings fieldset { min-width: 0; margin: 0; padding: 8px 12px 12px; border: 1px solid var(--chat-line, var(--border-light)); border-radius: 10px; }
.device-chat-room-settings legend { padding: 0 6px; color: var(--text-primary); font-size: var(--desktop-section-size, 16px); font-weight: 600; }
.device-chat-room-settings fieldset > p { margin: 4px 4px 10px; color: var(--text-secondary); font-size: var(--desktop-control-size, 13px); }
.device-chat-room-settings .device-chat-device-option { display: flex; align-items: center; gap: 10px; min-height: 38px; box-sizing: border-box; margin: 2px 0; padding: 6px 8px; border-radius: 8px; cursor: pointer; transition: background-color 120ms ease; }
.device-chat-room-settings .device-chat-device-option:hover { background: var(--bg-hover); }
.device-chat-room-settings .device-chat-device-checkbox { flex: 0 0 16px; width: 16px; height: 16px; min-height: 16px; margin: 0; padding: 0; accent-color: var(--text-accent, var(--accent-blue)); }
.device-chat-device-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-primary); }
.device-chat-device-status { flex: none; color: var(--text-secondary); font-size: var(--desktop-caption-size, 12px); }
.device-chat-device-status.is-online { color: var(--text-accent, var(--accent-blue)); }
.device-chat-settings-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; margin-top: 12px; }
</style>

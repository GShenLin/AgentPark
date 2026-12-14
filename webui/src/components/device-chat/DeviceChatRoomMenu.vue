<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { nextTick, onMounted, onScopeDispose, ref } from 'vue'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'

const props = defineProps<{
  anchor: { x: number; y: number }
  title: string
  canManage: boolean
  deleteRoom: () => Promise<void>
}>()
const emit = defineEmits<{ close: []; manage: [] }>()
const overlay = ref<HTMLElement | null>(null)
const panel = ref<HTMLElement | null>(null)
const position = ref({ left: '0px', top: '0px' })
const confirming = ref(false)
const busy = ref(false)
const error = ref('')

function positionMenu() {
  if (!overlay.value || !panel.value) return
  const bounds = overlay.value.getBoundingClientRect()
  const margin = 8
  position.value = {
    left: `${Math.max(margin, Math.min(props.anchor.x - bounds.left, bounds.width - panel.value.offsetWidth - margin))}px`,
    top: `${Math.max(margin, Math.min(props.anchor.y - bounds.top, bounds.height - panel.value.offsetHeight - margin))}px`,
  }
}

function close() {
  if (!busy.value) emit('close')
}

function confirm(value: boolean) {
  confirming.value = value
  error.value = ''
  void nextTick(() => {
    positionMenu()
    panel.value?.focus({ preventScroll: true })
  })
}

async function removeRoom() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await props.deleteRoom()
    emit('close')
  } catch (cause) {
    error.value = `删除会话失败：${cause instanceof Error ? cause.message : String(cause)}`
    await nextTick(positionMenu)
  } finally { busy.value = false }
}

onMounted(() => {
  positionMenu()
  panel.value?.focus({ preventScroll: true })
  window.addEventListener('resize', positionMenu)
})
onScopeDispose(() => window.removeEventListener('resize', positionMenu))
</script>

<template>
  <div ref="overlay" class="room-menu-overlay" @pointerdown.self="close" @contextmenu.self.prevent="close">
    <section ref="panel" class="room-menu" :class="{ 'is-confirming': confirming }" :style="position"
      :aria-label="`${title}的会话操作`" :aria-busy="busy" tabindex="-1"
      @contextmenu.prevent @keydown.esc.stop.prevent="close">
      <template v-if="!confirming">
        <ActionButton v-if="canManage" variant="menu" @click="emit('manage')">管理群聊</ActionButton>
        <DangerButton variant="menu" @click="confirm(true)">删除会话</DangerButton>
      </template>
      <template v-else>
        <p>确定删除「{{ title }}」？本机会话记录及附件将被清除，此操作不可撤销。已排队的消息仍会发送，不影响其他设备或群聊成员关系。收到新消息后，会话会重新出现。</p>
        <p v-if="error" class="room-menu-error" role="alert">{{ appErrorMessage(error) }}</p>
        <div class="room-menu-actions">
          <ActionButton compact :disabled="busy" @click="confirm(false)">取消删除</ActionButton>
          <DangerButton compact :disabled="busy" @click="removeRoom">{{ busy ? '删除中…' : '确认删除' }}</DangerButton>
        </div>
      </template>
    </section>
  </div>
</template>

<style scoped>
.room-menu-overlay { position: absolute; inset: 0; z-index: 2; }
.room-menu {
  position: absolute; box-sizing: border-box; min-width: 148px; max-width: calc(100% - 16px);
  max-height: calc(100% - 16px); overflow: auto; padding: 6px; border: 1px solid var(--ui-dialog-border);
  border-radius: 10px; background: var(--ui-dialog-background); color: var(--ui-dialog-text);
  box-shadow: var(--ui-dialog-shadow); font-size: var(--desktop-control-size, 13px);
}
.room-menu:focus { outline: none; }
.room-menu.is-confirming { width: 320px; padding: 12px; }
.room-menu :is(.action-button, .danger-button).menu { min-height: 44px; }
.room-menu p { margin: 0 0 10px; overflow-wrap: anywhere; }
.room-menu-error { color: var(--ui-danger-text); }
.room-menu-actions { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: 8px; }
</style>

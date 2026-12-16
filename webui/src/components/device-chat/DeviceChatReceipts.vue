<script setup lang="ts">
import { computed } from 'vue'
import { chatName, type ChatDelivery, type ChatDirectory } from '../../deviceChatApi'
import DeviceChatAvatar from './DeviceChatAvatar.vue'

const props = defineProps<{ deliveries: ChatDelivery[]; directory: ChatDirectory | null }>()
const stages: Record<ChatDelivery['state'], string> = {
  pending: '未送达', failed: '未送达', cancelling: '未送达', cancelled: '未送达',
  delivered: '已送达', read: '已读', recalled: '已撤回',
}
function deliveryDescription(delivery: ChatDelivery) {
  switch (delivery.state) {
    case 'pending': return (delivery.bytes_sent ?? 0) > 0 ? '附件待确认或继续传输' : '等待送达'
    case 'failed': return delivery.error === 'reply_unsupported' ? '对方版本不支持引用回复' : '群成员变更或消息冲突'
    case 'cancelling': return '正在取消传输'
    case 'cancelled': return '传输已取消'
    case 'delivered':
      return props.directory?.read_receipts_unavailable?.includes(delivery.target)
        ? '对方版本不支持已读回执'
        : '等待已读回执'
    case 'read': return undefined
  }
}
const read = computed(() => props.deliveries.filter(delivery => delivery.state === 'read').length)
const status = computed(() => {
  const { deliveries } = props
  const only = deliveries.length === 1 ? deliveries[0] : undefined
  if (only) return stages[only.state]
  if (read.value) return `已读 ${read.value}/${deliveries.length}`
  const delivered = deliveries.filter(delivery => delivery.state === 'delivered').length
  return delivered ? `已送达 ${delivered}/${deliveries.length}` : '未送达'
})
</script>

<template>
  <details v-if="deliveries.length > 1" class="device-chat-delivery">
    <summary><span v-if="read" class="device-chat-check" aria-hidden="true">✔</span> {{ status }}</summary>
    <div v-for="delivery in deliveries" :key="delivery.target" class="device-chat-delivery-detail" :title="deliveryDescription(delivery)">
      <DeviceChatAvatar :avatar="directory?.avatars?.[delivery.target]" :label="chatName(directory, delivery.target)" />
      <span v-if="delivery.state === 'read'" class="device-chat-check" aria-hidden="true">✔</span>
      {{ delivery.error === 'reply_unsupported' ? deliveryDescription(delivery) : stages[delivery.state] }}
    </div>
  </details>
  <span v-else-if="deliveries[0]" class="device-chat-delivery" :title="deliveryDescription(deliveries[0])">
    <span v-if="read" class="device-chat-check" aria-hidden="true">✔</span>
    {{ deliveries[0].error === 'reply_unsupported' ? deliveryDescription(deliveries[0]) : status }}
  </span>
</template>

<style scoped>
.device-chat-check { color: var(--device-chat-read-color, var(--accent-green)); font-weight: 800; }
.device-chat-delivery summary { cursor: pointer; }
.device-chat-delivery-detail { --device-avatar-size: 20px; display: flex; align-items: center; gap: 5px; margin-top: 5px; }
</style>

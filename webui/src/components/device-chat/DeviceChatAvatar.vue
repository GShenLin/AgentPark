<script setup lang="ts">
import { computed } from 'vue'
import type { ChatAvatar } from '../../deviceChatApi'
import { chatAvatars } from './chatAvatars'

const props = defineProps<{ avatar?: ChatAvatar; label?: string; group?: boolean; loading?: boolean }>()
const position = computed(() => props.group ? '100% 100%' : chatAvatars[props.avatar ?? 'device'] ?? chatAvatars.device)
</script>

<template>
  <span class="device-chat-avatar" :class="{ 'is-loading': loading }" :style="{ backgroundPosition: position }" :role="label ? 'img' : undefined"
    :aria-label="label" :aria-hidden="label ? undefined : true"></span>
</template>

<style scoped>
.device-chat-avatar {
  display: inline-block; flex: none; width: var(--device-avatar-size, 36px); aspect-ratio: 1;
  border-radius: 10px; background-color: var(--bg-tertiary);
  background-image: url('./device-chat-portraits.png'); background-size: 300% 300%; background-repeat: no-repeat;
}
.device-chat-avatar.is-loading { background-image: none; }
</style>

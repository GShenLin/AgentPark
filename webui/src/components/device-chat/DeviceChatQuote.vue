<script setup lang="ts">
import { chatName, type ChatDirectory, type ChatMessageRef, type ChatQuote } from '../../deviceChatApi'

defineProps<{ reference: ChatMessageRef; quote?: ChatQuote; directory: ChatDirectory | null }>()
</script>

<template>
  <blockquote class="device-chat-quote" aria-label="引用消息">
    <strong>{{ reference.sender === directory?.me ? '你' : chatName(directory, reference.sender) }}</strong>
    <span v-if="quote?.state === 'available'">{{ quote.text || `${quote.attachments} 个附件` }}</span>
    <span v-else-if="quote?.state === 'recalled'">原消息已撤回</span>
    <span v-else-if="quote?.state === 'unavailable'">原消息不在本机历史中</span>
    <span v-else>已选中一条引用消息</span>
  </blockquote>
</template>

<style scoped>
.device-chat-quote {
  display: grid;
  gap: 2px;
  min-width: 0;
  margin: 0;
  padding: 5px 9px;
  border-inline-start: 3px solid var(--chat-line, var(--border-light));
  border-radius: 4px;
  background: color-mix(in srgb, var(--bg-secondary) 75%, transparent);
  color: var(--text-secondary);
  font-size: 12px;
  line-height: 1.4;
  overflow-wrap: anywhere;
}
.device-chat-quote strong { color: var(--text-primary); }
.device-chat-quote span { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; white-space: pre-wrap; }
</style>

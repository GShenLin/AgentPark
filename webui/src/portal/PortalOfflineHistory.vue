<script setup lang="ts">
import { ref, watch } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import { t } from '../i18n'
import { readOfflineChats, type OfflineChat, type OfflineHistoryAccess } from './offlineHistory'

const props = defineProps<{ access: OfflineHistoryAccess }>()
const open = defineModel<boolean>('open', { required: true })
const chats = ref<OfflineChat[]>([])
const selected = ref<OfflineChat>()
const loading = ref(false)
const failed = ref(false)

watch([open, () => props.access.scope], async ([visible], _, onCleanup) => {
  chats.value = []
  selected.value = undefined
  failed.value = false
  if (!visible) return
  let current = true
  onCleanup(() => { current = false })
  loading.value = true
  try {
    const saved = await readOfflineChats(props.access)
    if (current) chats.value = saved
  } catch (error) {
    if (current) failed.value = true
    console.warn('Unable to read offline chats', error)
  } finally { if (current) loading.value = false }
}, { immediate: true })
</script>

<template>
  <MobileActionSheet v-model:open="open" :title="t('mobile.offlineChats')">
    <p class="history-note">{{ t('mobile.offlineChatsHint') }}</p>
    <div class="history-content">
      <template v-if="selected">
        <ActionButton compact @click="selected = undefined">{{ t('common.back') }}</ActionButton>
        <h3>{{ selected.title || selected.node }}</h3>
        <p class="history-note">{{ [selected.device, selected.graph, selected.node].filter(Boolean).join(' · ') }}</p>
        <p v-if="selected.truncated" class="history-note">{{ t('mobile.offlineChatsTruncated') }}</p>
        <article v-for="(message, index) in selected.messages" :key="index" class="saved-message">
          <header><strong>{{ t(message.role === 'user' ? 'memory.user' : 'memory.role.assistant') }}</strong><time>{{ message.time }}</time></header>
          <p>{{ message.text }}</p>
        </article>
      </template>
      <p v-else-if="loading" role="status">{{ t('common.loading') }}</p>
      <p v-else-if="failed" role="alert">{{ t('mobile.offlineChatsError') }}</p>
      <ul v-else-if="chats.length" class="saved-chats">
        <li v-for="chat in chats" :key="chat.id">
          <button type="button" @click="selected = chat">
            <strong>{{ chat.title || chat.node }}</strong>
            <small>{{ [chat.device, chat.graph, chat.node].filter(Boolean).join(' · ') }}</small>
          </button>
        </li>
      </ul>
      <p v-else class="history-note">{{ t('mobile.offlineChatsEmpty') }}</p>
    </div>
  </MobileActionSheet>
</template>

<style scoped>
p, h3 { margin: 0; }
.history-note { color: var(--text-secondary); font-size: 13px; }
.history-content { display: grid; gap: 10px; max-height: min(65dvh, 560px); overflow: auto; overscroll-behavior: contain; }
.history-content > button { justify-self: start; }
.saved-chats { margin: 0; padding: 0; list-style: none; }
.saved-chats li + li { border-top: 1px solid var(--border-subtle); }
.saved-chats button, .saved-message { width: 100%; display: grid; gap: 4px; padding: 10px 12px; min-width: 0; overflow-wrap: anywhere; }
.saved-chats button { min-height: 48px; text-align: start; color: var(--text-primary); background: transparent; border: 0; }
.saved-chats button:hover { background: var(--bg-hover); }
.saved-chats small, time { color: var(--text-secondary); font-size: 12px; }
.saved-message { border: 1px solid var(--border-light); border-radius: 10px; }
.saved-message header { display: flex; align-items: baseline; justify-content: space-between; gap: 6px; }
.saved-message p { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.6; }
</style>

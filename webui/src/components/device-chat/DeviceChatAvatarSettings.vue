<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { onScopeDispose, ref, watch } from 'vue'
import { getActiveApiBase } from '../../api'
import { deviceChatApi, type ChatAvatar } from '../../deviceChatApi'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DeviceChatAvatar from './DeviceChatAvatar.vue'
import { chatAvatars, randomChatAvatar } from './chatAvatars'
import { notifyLocalDeviceAvatarSaved } from './useLocalDeviceAvatar'

const props = defineProps<{ avatar?: ChatAvatar }>()
const emit = defineEmits<{ saved: [avatar: ChatAvatar]; cancel: []; busy: [value: boolean] }>()
const controller = new AbortController()
const base = getActiveApiBase()
const api = deviceChatApi(base, controller.signal)
const selected = ref<ChatAvatar>(props.avatar ?? 'device')
const saving = ref(false)
const error = ref('')
watch(saving, value => emit('busy', value), { flush: 'sync' })

async function save() {
  if (saving.value) return
  saving.value = true
  error.value = ''
  try {
    const profile = await api.setAvatar(selected.value)
    if (controller.signal.aborted) return
    notifyLocalDeviceAvatarSaved(base, profile.avatar)
    emit('saved', profile.avatar)
  } catch (e) {
    if (!controller.signal.aborted) error.value = e instanceof Error ? e.message : String(e)
  } finally { saving.value = false }
}

onScopeDispose(() => controller.abort())
</script>

<template>
  <form class="device-avatar-form" @submit.prevent="save">
    <fieldset :disabled="saving">
      <legend>{{ t('personal.chooseAvatar') }}</legend>
      <div class="device-avatar-options">
        <label v-for="(_, id) in chatAvatars" :key="id">
          <input v-model="selected" type="radio" name="chat-avatar" :value="id" />
          <span class="device-avatar-option"><DeviceChatAvatar :avatar="id" />{{ t(`personal.avatarOption.${id}`) }}</span>
        </label>
      </div>
    </fieldset>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
    <div class="device-avatar-actions">
      <ActionButton :disabled="saving" @click="selected = randomChatAvatar(selected)">{{ t('personal.randomAvatar') }}</ActionButton>
      <ActionButton :disabled="saving" @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
      <ActionButton type="submit" variant="primary" :disabled="saving">{{ t(saving ? 'common.saving' : 'personal.saveAvatar') }}</ActionButton>
    </div>
  </form>
</template>

<style scoped>
.device-avatar-form { padding: 16px; overflow: auto; }
.device-avatar-form fieldset { min-width: 0; max-width: 460px; margin: 0; border: 0; padding: 0; }
.device-avatar-form legend { margin-bottom: 12px; font-size: 13px; font-weight: 600; }
.device-avatar-options { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(76px, 100%), 1fr)); gap: 8px; }
.device-avatar-options label { position: relative; cursor: pointer; }
.device-avatar-options input { position: absolute; opacity: 0; }
.device-avatar-option {
  --device-avatar-size: 48px;
  display: grid; justify-items: center; gap: 6px; padding: 8px 4px; border: 1px solid var(--border-light);
  border-radius: 10px; background: var(--bg-secondary); font-size: 12px;
}
.device-avatar-options input:checked + span { background: var(--accent-blue-soft); border-color: var(--accent-blue); }
.device-avatar-options input:focus-visible + span { outline: 2px solid var(--accent-blue); outline-offset: 2px; }
.device-avatar-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 16px; }
</style>

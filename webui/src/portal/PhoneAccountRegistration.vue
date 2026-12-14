<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { completePhoneBinding, phoneBindingPending, requestPhoneBindingCode } from '../mobile/androidPhoneBinding'
import ActionButton from '../components/ActionButton.vue'
import { t } from '../i18n'
import { personalRequest } from './personalApi'

const props = defineProps<{ account: string }>()
const emit = defineEmits<{ refresh: [] }>()
const error = ref('')
const busy = ref(false)
const controller = new AbortController()
async function register() {
  if (!phoneBindingPending() || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const code = await requestPhoneBindingCode()
    const signal = controller.signal
    const preview = await (await personalRequest('authorization/bind/preview', { code }, 'POST', signal)).json()
    if (preview.account !== props.account || typeof preview.account_id !== 'string') throw new Error(t('mobile.accountChanged'))
    await personalRequest('authorization/bind/confirm', { code, account_id: preview.account_id }, 'POST', signal)
    completePhoneBinding()
    emit('refresh')
  } catch (cause) {
    if (!controller.signal.aborted) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally { busy.value = false }
}
onMounted(register)
onUnmounted(() => controller.abort())
</script>

<template>
  <p v-if="busy" role="status">{{ t('mobile.addingPhone') }}</p>
  <div v-else-if="error" role="alert">
    <p>{{ t('mobile.addPhoneFailed') }} {{ error }}</p>
    <ActionButton compact @click="register">{{ t('mobile.retryPhone') }}</ActionButton>
  </div>
</template>

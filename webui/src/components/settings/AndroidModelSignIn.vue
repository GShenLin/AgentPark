<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { getActiveApiBase, requestApiJson } from '../../api'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import { applyResponsesApiDefaults } from './providerConfigDefaults'

const props = defineProps<{ accountId?: string }>()
const emit = defineEmits<{ authorized: [id: string, provider: Record<string, unknown>] }>()
const pending = ref(false)
const error = ref('')
const current = ref('')
let timer: ReturnType<typeof setTimeout> | undefined
let mounted = true
const sessionKey = 'agentpark.android.chatgpt-signin'

async function poll(attempt: string) {
  try {
    const result = await requestApiJson(getActiveApiBase(), '/api/provider-auth/android/attempts/' + encodeURIComponent(attempt))
    if (!mounted || current.value !== attempt) return
    if (result.phase === 'waiting' || result.phase === 'exchanging') {
      timer = setTimeout(() => void poll(attempt), 1500)
      return
    }
    if (result.phase !== 'ready') throw new Error(result.error || t('mobile.loginFailed'))
    const common = { type: 'openai', private: true, supportmode: ['chat'] }
    const provider = { ...common, authMode: 'chatgpt_plan',
      authAccountId: result.account_id, baseUrl: 'https://api.openai.com/v1', responsesApi: true,
      models: result.models, model: result.models[0] }
    applyResponsesApiDefaults(provider)
    emit('authorized', 'ChatGPT-' + result.account_id, provider)
  } catch (cause) {
    if (!mounted || current.value !== attempt) return
    error.value = appErrorMessage(cause)
  }
  sessionStorage.removeItem(sessionKey)
  current.value = ''
  pending.value = false
}

async function start(accountId?: string) {
  pending.value = true
  error.value = ''
  try {
    const result = await requestApiJson(getActiveApiBase(), '/api/provider-auth/android/start',
      { method: 'POST', body: JSON.stringify({ account_id: accountId }) })
    sessionStorage.setItem(sessionKey, result.attempt)
    current.value = result.attempt
    window.location.assign(result.url)
    void poll(result.attempt)
  } catch (cause) {
    error.value = appErrorMessage(cause)
    pending.value = false
  }
}

async function cancel() {
  try {
    await requestApiJson(getActiveApiBase(), '/api/provider-auth/android/attempts/' + encodeURIComponent(current.value), { method: 'DELETE' })
    clearTimeout(timer)
    current.value = ''
    sessionStorage.removeItem(sessionKey)
    pending.value = false
  } catch (cause) {
    error.value = appErrorMessage(cause)
  }
}

onMounted(() => {
  const saved = sessionStorage.getItem(sessionKey)
  if (saved) {
    const attempt = saved
    current.value = attempt
    pending.value = true
    void poll(attempt)
  }
})
onUnmounted(() => { mounted = false; clearTimeout(timer) })
</script>

<template>
  <div class="android-sign-in">
    <ActionButton :disabled="pending" @click="start()">Continue with ChatGPT</ActionButton>
    <ActionButton v-if="props.accountId" :disabled="pending" @click="start(props.accountId)">{{ t('mobile.reauthorizeChatGPT') }}</ActionButton>
    <small v-if="pending" role="status">{{ t('mobile.browserLoginPending') }}</small>
    <ActionButton v-if="pending && current" @click="cancel">{{ t('common.cancel') }}</ActionButton>
    <small v-if="error" role="alert">{{ error }}</small>
    <small>{{ t('mobile.modelAccess') }}</small>
  </div>
</template>

<style scoped>
.android-sign-in { display: grid; gap: .5rem; }
</style>

<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, onUnmounted, ref } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
import { t } from '../i18n'
import { enterDirectory, personalRequest, PersonalRequestError } from './personalApi'

const props = defineProps<{ method: 'phone' | 'email'; register: boolean }>()
const identifier = ref(''), code = ref(''), error = ref(''), busy = ref(false), sent = ref(false)
const form = ref<HTMLFormElement>()
const controller = new AbortController()
const email = computed(() => props.method === 'email')
const valid = computed(() => email.value ? /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(identifier.value.trim()) : /^1[0-9]{10}$/.test(identifier.value))
async function request(submit: boolean) {
  if (busy.value || !valid.value || (submit && !form.value?.reportValidity())) return
  busy.value = true
  error.value = ''
  const action = props.register ? (submit ? 'register' : 'register-code') : (submit ? 'login' : 'send')
  const body: Record<string, string> = { [email.value ? 'email' : 'phone']: identifier.value.trim() }
  if (submit) body.code = code.value
  try {
    await personalRequest((email.value ? 'email/' : 'sms/') + action, body, 'POST', controller.signal)
    if (controller.signal.aborted) return
    if (submit) enterDirectory()
    else sent.value = true
  } catch (cause) {
    if (controller.signal.aborted) return
    if (cause instanceof PersonalRequestError && cause.status === 409 && props.register) error.value = t('pa.alreadyRegistered')
    else if (cause instanceof PersonalRequestError && cause.message === 'Register this account first.') error.value = t('pa.registerFirst')
    else if (cause instanceof PersonalRequestError && cause.status === 401) error.value = t('pa.invalidCode')
    else error.value = String(cause)
  } finally { busy.value = false }
}
onUnmounted(() => controller.abort())
</script>
<template>
  <form ref="form" @submit.prevent="request(true)">
    <label>{{ t(email ? 'pa.email' : 'pa.phone') }}
      <FormTextInput v-model="identifier" :type="email ? 'email' : 'tel'" :autocomplete="email ? 'email' : 'tel-national'"
        :maxlength="email ? 254 : 11" required :disabled="busy" @update:model-value="sent = false; code = ''; error = ''" />
    </label>
    <p>{{ t(email ? 'pa.emailNotice' : 'pa.privacy') }}</p>
    <ActionButton :disabled="busy || !valid" type="button" @click="request(false)">{{ t('pa.send') }}</ActionButton>
    <p v-if="sent" role="status">{{ t(email ? 'pa.emailSent' : 'pa.sent') }}</p>
    <label>{{ t('pa.code') }}<FormTextInput v-model="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" required /></label>
    <ActionButton variant="primary" type="submit" :disabled="busy || !valid || !/^[0-9]{6}$/.test(code)">{{ t(register ? 'pa.createAccount' : 'account.signIn') }}</ActionButton>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
  </form>
</template>
<style scoped>
form, label { display: grid; gap: 8px; }
p { margin: 0; color: var(--text-secondary); }
[role=alert] { color: var(--ui-danger-text); }
</style>

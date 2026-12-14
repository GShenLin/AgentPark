<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { onUnmounted, ref } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
import { t } from '../i18n'
import { enterDirectory, personalRequest, PersonalRequestError } from './personalApi'

const props = defineProps<{ register: boolean }>()
const username = ref(''), password = ref(''), confirmation = ref('')
const error = ref(''), busy = ref(false)
const controller = new AbortController()
onUnmounted(() => controller.abort())

async function submit() {
  if (busy.value) return
  error.value = ''
  if (props.register && Array.from(password.value).length < 8) {
    error.value = t('account.passwordLength')
    return
  }
  if (props.register && confirmation.value !== password.value) {
    error.value = t('pa.mismatch')
    return
  }
  busy.value = true
  try {
    const body: Record<string, string> = { username: username.value.trim(), password: password.value }
    if (props.register) body.confirmation = confirmation.value
    await personalRequest(props.register ? 'password-register' : 'password-login', body, 'POST', controller.signal)
    if (!controller.signal.aborted) enterDirectory()
  } catch (cause) {
    if (cause instanceof PersonalRequestError && cause.status === 409) error.value = t('pa.alreadyRegistered')
    else if (cause instanceof PersonalRequestError && cause.status === 401) error.value = t('pa.badCredentials')
    else if (!controller.signal.aborted) error.value = appErrorMessage(cause, '账号验证失败，请稍后重试。')
  } finally { busy.value = false }
}
</script>

<template>
  <form @submit.prevent="submit">
    <label>{{ t('pa.username') }}<FormTextInput v-model="username" name="username" autocomplete="username" maxlength="100" required /></label>
    <label>{{ t('account.password') }}
      <FormTextInput v-model="password" type="password" name="password" :autocomplete="register ? 'new-password' : 'current-password'"
        :placeholder="register ? t('account.passwordLength') : undefined" maxlength="256" required />
    </label>
    <label v-if="register">{{ t('pa.confirmPassword') }}
      <FormTextInput v-model="confirmation" type="password" name="confirmation" autocomplete="new-password" maxlength="256" required />
    </label>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
    <ActionButton type="submit" variant="primary" block :disabled="busy || !username.trim()">{{ t(register ? 'pa.register' : 'account.signIn') }}</ActionButton>
  </form>
</template>

<style scoped>
form, label { display: grid; gap: 6px; }
form { gap: 13px; }
[role="alert"] { color: var(--ui-danger-text); margin: 0; }
</style>

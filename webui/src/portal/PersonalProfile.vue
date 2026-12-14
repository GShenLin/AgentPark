<script setup lang="ts">
import { ref } from 'vue'
import { personalRequest } from './personalApi'
import { t } from '../i18n'
import ActionButton from '../components/ActionButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
const props = defineProps<{ account: string; passwordAccount?: boolean }>()
const password = ref('')
const emit = defineEmits<{ signedOut: [] }>()
const mode = ref<'change-phone' | 'delete'>(props.passwordAccount ? 'delete' : 'change-phone')
const phone = ref(''), code = ref(''), newCode = ref(''), message = ref(''), busy = ref(false)
async function send(existing: boolean) {
  busy.value = true
  try {
    if (existing) await personalRequest('profile-code')
    else await personalRequest('change-phone-code', { phone: phone.value })
    message.value = t('pa.sent')
  } catch (e) { message.value = String(e) }
  finally { busy.value = false }
}
async function submit() {
  if (mode.value === 'delete' && !window.confirm(t('pa.deletePrompt'))) return
  busy.value = true
  try {
    const body: Record<string, string> = props.passwordAccount ? { password: password.value } : { code: code.value }
    if (mode.value === 'change-phone') Object.assign(body, { phone: phone.value, new_code: newCode.value })
    await personalRequest('profile/' + mode.value, body)
    emit('signedOut')
  } catch (e) { message.value = String(e) }
  finally { busy.value = false }
}
</script>
<template>
  <details><summary>{{ t('pa.manageAccount') }} · {{ account }}</summary>
    <form @submit.prevent="submit">
      <select v-model="mode" :aria-label="t('pa.manageAccount')">
        <option v-if="!passwordAccount" value="change-phone">{{ t('pa.changePhone') }}</option><option value="delete">{{ t('pa.delete') }}</option>
      </select>
      <label v-if="passwordAccount">{{ t('account.password') }}<FormTextInput v-model="password" type="password" autocomplete="current-password" required /></label>
      <label v-else>{{ account }} · {{ t('pa.code') }}<FormTextInput v-model="code" maxlength="6" inputmode="numeric" required /></label>
      <ActionButton v-if="!passwordAccount" type="button" :disabled="busy" @click="send(true)">{{ t('pa.send') }}</ActionButton>
      <template v-if="mode === 'change-phone'">
        <label>{{ t('pa.newPhone') }}<FormTextInput v-model="phone" type="tel" maxlength="11" required /></label>
        <ActionButton type="button" :disabled="busy || !/^1[0-9]{10}$/.test(phone)" @click="send(false)">{{ t('pa.sendNew') }}</ActionButton>
        <label>{{ t('pa.newCode') }}<FormTextInput v-model="newCode" maxlength="6" inputmode="numeric" required /></label>
      </template>
      <p v-else>{{ t('pa.deletePrompt') }}</p>
      <ActionButton type="submit" :disabled="busy">{{ t(mode === 'delete' ? 'pa.delete' : 'pa.changePhone') }}</ActionButton>
      <p role="status">{{ message }}</p>
    </form>
  </details>
</template>
<style scoped>form, label { display: grid; gap: 8px; } form { margin-top: 12px; } summary { cursor: pointer; }</style>

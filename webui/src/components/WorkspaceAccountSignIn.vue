<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { ref } from 'vue'
import { t } from '../i18n'
import { signInToWorkspace } from '../workspaceAccountsApi'
import ActionButton from './ActionButton.vue'
import ConversationWindow from './ConversationWindow.vue'
import FormTextInput from './FormTextInput.vue'

defineProps<{ required?: boolean }>()
const emit = defineEmits<{ cancel: [] }>()
const username = ref('')
const password = ref('')
const busy = ref(false)
const error = ref('')

async function submit() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await signInToWorkspace(username.value.trim(), password.value)
    password.value = ''
    window.location.reload()
  } catch (cause) {
    password.value = ''
    error.value = cause instanceof Error ? cause.message : String(cause)
    busy.value = false
  }
}
</script>

<template>
  <ConversationWindow size="compact-form" :label="t('personal.switchAccount')" @close="!busy && !required && emit('cancel')">
    <form class="account-sign-in" @submit.prevent="submit">
      <header data-dialog-drag><h2>{{ t(required ? 'account.signIn' : 'personal.switchAccount') }}</h2></header>
      <label>{{ t('access.username') }}<FormTextInput v-model="username" maxlength="100" autocomplete="username" required autofocus /></label>
      <label>{{ t('account.password') }}<FormTextInput v-model="password" type="password" minlength="8" maxlength="256" autocomplete="current-password" required /></label>
      <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
      <footer>
        <ActionButton v-if="!required" :disabled="busy" @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" type="submit" :disabled="busy || !username.trim() || password.length < 8">
          {{ t(busy ? 'common.loading' : 'account.signIn') }}
        </ActionButton>
      </footer>
    </form>
  </ConversationWindow>
</template>

<style scoped>
.account-sign-in { display: grid; gap: 13px; overflow: auto; padding: 16px; }
h2, p { margin: 0; }
h2 { font-size: 17px; }
label { display: grid; gap: 6px; font-size: 13px; }
p { font-size: 13px; color: var(--ui-danger-text); overflow-wrap: anywhere; }
footer { display: flex; justify-content: flex-end; gap: 8px; }
</style>

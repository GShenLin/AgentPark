<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { ref } from 'vue'
import DangerButton from '../components/DangerButton.vue'
import { t } from '../i18n'

const props = defineProps<{ logout: () => Promise<void>; disabled?: boolean }>()
const emit = defineEmits<{ disconnected: [] }>()
const busy = ref(false)
const error = ref('')

async function disconnect() {
  if (busy.value || props.disabled) return
  busy.value = true
  error.value = ''
  try {
    await props.logout()
    emit('disconnected')
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="portal-disconnect">
    <DangerButton class="sign-out" :disabled="disabled || busy" @click="disconnect">{{ t('mobile.signOutPortal') }}</DangerButton>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
  </div>
</template>

<style scoped>
.portal-disconnect { display: grid; gap: 8px; }
.sign-out { min-height: 44px; }
p { margin: 0; color: var(--ui-danger-text); overflow-wrap: anywhere; }
</style>

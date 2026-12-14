<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { onMounted, onUnmounted, ref } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import ContactCodeForm from './ContactCodeForm.vue'
import { t } from '../i18n'
import { enterDirectory, personalRequest, PersonalRequestError } from './personalApi'

const props = defineProps<{ method: 'phone' | 'email' | 'browser'; register?: boolean }>()
const image = ref(''), error = ref('')
const busy = ref(false)
const controller = new AbortController()
let timer: ReturnType<typeof setTimeout> | undefined
async function browserCode() {
  busy.value = true
  image.value = error.value = ''
  try {
    const challenge = await (await personalRequest('browser-login/new', undefined, 'POST', controller.signal)).json()
    const qr = await import('qrcode')
    image.value = await qr.toDataURL(location.origin + '/#browser=' + challenge.code, { width: 280 })
    async function check() {
      if (controller.signal.aborted) return
      try {
        const res = await personalRequest('browser-login/check', { code: challenge.code, private: challenge.private }, 'POST', controller.signal)
        if (controller.signal.aborted) return
        if (res.status === 204) enterDirectory()
        else timer = setTimeout(check, 1500)
      } catch (cause) {
        if (controller.signal.aborted) return
        image.value = ''
        error.value = cause instanceof PersonalRequestError && cause.status === 410 ? t('portal.qrExpired') : String(cause)
      }
    }
    if (!controller.signal.aborted) timer = setTimeout(check, 1500)
  } catch (cause) { error.value = String(cause) }
  finally { busy.value = false }
}
onMounted(() => { if (props.method === 'browser') void browserCode() })
onUnmounted(() => { controller.abort(); clearTimeout(timer) })
</script>
<template>
  <ContactCodeForm v-if="props.method !== 'browser'" :method="props.method" :register="!!props.register" />
  <div v-else class="browser-code">
    <p>{{ t('pa.browserHelp') }}</p>
    <img v-if="image" :src="image" width="240" height="240" :alt="t('pa.loginQrImage')" />
    <p v-else-if="busy" role="status">{{ t('common.loading') }}</p>
    <ActionButton v-else-if="error" @click="browserCode">{{ t('portal.refreshQr') }}</ActionButton>
  </div>
  <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
</template>
<style scoped>
form, label, .browser-code { display: grid; gap: 8px; }
p { margin: 0; color: var(--text-secondary); }
img { max-width: 100%; height: auto; justify-self: center; }
[role=alert] { color: var(--ui-danger-text); }
</style>

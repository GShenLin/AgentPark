<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { onMounted, ref } from 'vue'
import { t } from '../i18n'
import ActionButton from '../components/ActionButton.vue'
import PortalCodeScanner from './PortalCodeScanner.vue'
import { accountAuthorization, personalRequest, type Authorization } from './personalApi'

const emit = defineEmits<{ refresh: [] }>()
const accountId = ref('')
const next = ref<Authorization>(), target = ref(''), account = ref(''), error = ref(''), busy = ref(false)
function scan(value: string) {
  const action = accountAuthorization(value, location.origin)
  if (action) void preview(action)
  else error.value = t('pa.wrongAuthorizationQr')
}

async function preview(action: Authorization) {
  error.value = ''
  next.value = undefined
  busy.value = true
  try {
    const data = await (await personalRequest('authorization/' + action.purpose + '/preview', { code: action.code })).json()
    target.value = data.target
    accountId.value = data.account_id
    account.value = data.account
    next.value = action
  } catch (cause) { error.value = String(cause) }
  finally { busy.value = false }
}
async function confirm() {
  if (!next.value) return
  busy.value = true
  error.value = ''
  try {
    await personalRequest('authorization/' + next.value.purpose + '/confirm', { code: next.value.code, account_id: accountId.value })
    next.value = undefined
    emit('refresh')
    message.value = t('pa.confirmed')
  } catch (cause) { error.value = String(cause) }
  finally { busy.value = false }
}
const message = ref('')
onMounted(() => {
  const url = new URL(location.href)
  url.search = ''
  const action = accountAuthorization(url.href, location.origin)
  if (action) {
    history.replaceState(history.state, '', location.pathname + location.search)
    void preview(action)
  }
})
</script>
<template>
  <section>
    <PortalCodeScanner v-if="!next" :busy="busy" :help="t('pa.scanHelp')" @scan="scan" @clear-error="message = error = ''" />
    <template v-else>
      <h2>{{ t(next.purpose === 'browser' ? 'pa.confirmBrowser' : 'pa.confirmBind') }}</h2>
      <p>{{ account }} · {{ target }}</p>
      <ActionButton :disabled="busy" variant="primary" @click="confirm">{{ t('pa.confirm') }}</ActionButton>
      <ActionButton :disabled="busy" @click="next = undefined">{{ t('common.cancel') }}</ActionButton>
    </template>
    <p v-if="message" role="status">{{ message }}</p>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
  </section>
</template>

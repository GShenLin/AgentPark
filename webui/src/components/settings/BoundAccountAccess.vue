<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { peerApi } from '../../peerNetworkApi'
import ActionButton from '../ActionButton.vue'

interface Account { id: string; label: string; read_only: boolean }
const accounts = ref<Account[]>([])
const busy = ref(false)
const error = ref('')

async function load(account?: Account) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const result = account
      ? await peerApi<{ members: Account[] }>(`/account-grants/${account.id}`, 'PUT', { read_only: !account.read_only })
      : await peerApi<{ members: Account[] }>('/account-grants')
    accounts.value = result.members
  } catch (cause) {
    error.value = appErrorMessage(cause instanceof Error ? cause.message : String(cause))
  } finally { busy.value = false }
}
onMounted(() => load())
</script>

<template>
  <section class="bound-accounts">
    <header>
      <h4>{{ t('deviceAccess.accounts') }}</h4>
      <ActionButton compact :disabled="busy" @click="load()">{{ t('common.refresh') }}</ActionButton>
    </header>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="!accounts.length" role="status">{{ t(busy ? 'common.loading' : 'deviceAccess.empty') }}</p>
    <div v-for="account in accounts" :key="account.id" class="account">
      <span><strong>{{ account.label }}</strong> · {{ t(account.read_only ? 'deviceAccess.readOnly' : 'deviceAccess.full') }}</span>
      <ActionButton compact :disabled="busy" @click="load(account)">
        {{ t(account.read_only ? 'deviceAccess.restore' : 'deviceAccess.restrict') }}
      </ActionButton>
    </div>
  </section>
</template>

<style scoped>
.bound-accounts { display: grid; gap: 12px; padding: 16px; border: 1px solid var(--border-subtle); border-radius: 12px; }
header, .account { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
h4, p { margin: 0; }
</style>

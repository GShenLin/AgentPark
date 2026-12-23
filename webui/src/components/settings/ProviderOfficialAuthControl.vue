<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, ref, watch } from 'vue'
import { copyText } from '../../clipboard'
import { importLocalCodexAccount, syncLocalCodexCredentials } from '../../codexCredentialSyncApi'
import { t } from '../../i18n'
import type { CodexAuthStatus } from '../../settingsApi'
import {
  activateProviderAccount,
  addProviderApiKeyAccount,
  deleteProviderAccount,
} from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import CodexAccountQuota from './CodexAccountQuota.vue'
import ProviderAccountPanel from './ProviderAccountPanel.vue'
import type { ProviderAccountActions } from './providerAccountPanel'

const props = defineProps<{
  oauthEnabled?: boolean
  oauthSupported?: boolean
  poolOnly?: boolean
  providerAuthId: string
  selectedAccountId?: string
  busy: boolean
  status: CodexAuthStatus | null
  error: string
  loginLink?: { url: string; manualCode: boolean } | null
  syncHandler?: (accountId?: string) => Promise<CodexAuthStatus>
  importHandler?: () => Promise<CodexAuthStatus>
  syncLabel?: string
  importLabel?: string
  activateHandler?: (accountId: string) => Promise<CodexAuthStatus>
  activateLabel?: string
  activateMessage?: string
  hintText?: string
}>()

const emit = defineEmits<{
  login: []
  submitLoginCode: []
  status: [value: CodexAuthStatus]
  account: [accountId: string]
}>()

const apiKey = ref('')
const alias = ref('')
const identity = ref('')
const accountError = ref('')
const accountBusy = ref(false)
const syncMessage = ref('')
const loginUrlField = ref<InstanceType<typeof FormTextInput> | null>(null)
const loginCopyMessage = ref('')
const quotaRevision = ref(0)
const codexOAuth = computed(() => props.oauthEnabled && props.providerAuthId === 'openai')
const matchingAccounts = computed(() =>
  (props.status?.accounts ?? []).filter(account => (
    account.kind === (props.oauthEnabled ? 'oauth' : 'api_key') && !account.endpointId
  )),
)

const addingKey = ref(false)
const actions = computed<ProviderAccountActions>(() => {
  if (!props.oauthEnabled) return { add: {
    label: t('provider.addKeyAccount'), expanded: addingKey.value, run: () => { addingKey.value = !addingKey.value },
  } }
  const result: ProviderAccountActions = {}
  if (props.oauthSupported) {
    result.add = {
      label: props.status?.authorized ? t('settingsDetail.addOAuthAccount') : t('settingsDetail.loginProvider', { provider: props.providerAuthId }),
      run: () => emit('login'),
    }
  }
  if (props.syncHandler || codexOAuth.value) {
    result.sync = {
      label: props.syncLabel || t('settingsDetail.syncCodex'),
      title: codexOAuth.value ? t('settingsDetail.syncCodexHint') : undefined,
      run: () => syncLocal(false),
    }
  }
  if (props.importHandler || codexOAuth.value) {
    result.importLocal = {
      label: props.importLabel || t('settingsDetail.importCodex'),
      run: () => syncLocal(true),
    }
  }
  return result
})
const rows = computed(() => matchingAccounts.value.map(account => {
  const selected = props.poolOnly ? account.active : props.selectedAccountId === account.id
  const description = [
    account.kind,
    !props.poolOnly && selected && t('settingsDetail.currentProviderAccount'),
    account.active && t('settingsDetail.globalActiveAccount'),
  ].filter(Boolean).join(' · ')
  return { id: account.id, label: account.alias || account.identity || account.id, selected, description }
}))
const panelHint = computed(() => {
  if (props.hintText) return props.hintText
  if (props.poolOnly) {
    return codexOAuth.value ? t('settingsDetail.codexPoolHint') : t('settingsDetail.oauthPoolHint')
  }
  return codexOAuth.value ? t('settingsDetail.codexAccountSelectionHint') : undefined
})
watch(() => props.loginLink?.url, () => { loginCopyMessage.value = '' })

async function copyLoginUrl() {
  const url = props.loginLink?.url
  if (!url) return
  let message = '已复制登录网址。'
  try {
    await copyText(url)
  } catch {
    loginUrlField.value?.select()
    message = '网址已选中，请按 Ctrl+C 或 ⌘C 复制。'
  }
  if (props.loginLink?.url === url) loginCopyMessage.value = message
}
let contextRevision = 0

watch(() => [props.providerAuthId, props.selectedAccountId, props.oauthEnabled], () => {
  contextRevision += 1
  accountError.value = ''
  syncMessage.value = ''
}, { flush: 'sync' })

async function syncLocal(importAccount = false) {
  if (accountBusy.value || props.busy) return
  const revision = contextRevision
  accountBusy.value = true
  accountError.value = ''
  syncMessage.value = ''
  try {
    const targetAccountId = (props.poolOnly ? undefined : props.selectedAccountId) || props.status?.activeAccountId
    const nextStatus = importAccount
      ? (props.importHandler ? await props.importHandler() : (await importLocalCodexAccount()).status)
      : (props.syncHandler ? await props.syncHandler(targetAccountId) : (await syncLocalCodexCredentials(targetAccountId)).status)
    if (revision !== contextRevision) return
    emit('status', nextStatus)
    quotaRevision.value += 1
    if (props.importHandler || props.syncHandler) {
      syncMessage.value = importAccount ? t('settingsDetail.localCliImported') : t('settingsDetail.localCliSynced')
    } else {
      syncMessage.value = importAccount
        ? '本机 Codex 账号已导入。要切换到该账号，请在下方选择并保存。'
        : '已更新匹配账号的本机 Codex 凭据。'
    }
  } catch (error) {
    if (revision === contextRevision) accountError.value = String((error as Error)?.message || error)
  } finally {
    accountBusy.value = false
  }
}

async function select(accountId: string) {
  if (!props.providerAuthId) return
  if (props.poolOnly) {
    await setGlobalDefault(accountId)
    return
  }
  if (codexOAuth.value) {
    emit('account', accountId)
    return
  }
  accountBusy.value = true
  accountError.value = ''
  try {
    emit('status', await activateProviderAccount(props.providerAuthId, accountId))
    emit('account', accountId)
  } catch (error) {
    accountError.value = String((error as Error)?.message || error)
  } finally {
    accountBusy.value = false
  }
}

async function setGlobalDefault(accountId: string) {
  if (!props.providerAuthId || accountBusy.value || props.busy) return
  const revision = contextRevision
  accountBusy.value = true
  accountError.value = ''
  syncMessage.value = ''
  try {
    const next = props.activateHandler
      ? await props.activateHandler(accountId)
      : await activateProviderAccount(props.providerAuthId, accountId)
    if (revision !== contextRevision) return
    emit('status', next)
    syncMessage.value = props.activateMessage || t('settingsDetail.globalDefaultAccountUpdated')
  } catch (error) {
    if (revision === contextRevision) accountError.value = String((error as Error)?.message || error)
  } finally {
    accountBusy.value = false
  }
}

async function remove(accountId: string) {
  if (!props.providerAuthId) return
  accountBusy.value = true
  accountError.value = ''
  try {
    emit('status', await deleteProviderAccount(props.providerAuthId, accountId))
    if (props.selectedAccountId === accountId) emit('account', '')
  } catch (error) {
    accountError.value = String((error as Error)?.message || error)
  } finally {
    accountBusy.value = false
  }
}

async function addApiKey() {
  const key = apiKey.value.trim()
  const accountIdentity = identity.value.trim() || alias.value.trim()
  if (!key || !accountIdentity || !props.providerAuthId) {
    accountError.value = 'API Key 和账号标识不能为空。'
    return
  }
  accountBusy.value = true
  accountError.value = ''
  try {
    const next = await addProviderApiKeyAccount(props.providerAuthId, {
      apiKey: key,
      alias: alias.value.trim(),
      identity: accountIdentity,
    })
    emit('status', next)
    if (next.activeAccountId) emit('account', next.activeAccountId)
    addingKey.value = false
    apiKey.value = ''
    alias.value = ''
    identity.value = ''
  } catch (error) {
    accountError.value = String((error as Error)?.message || error)
  } finally {
    accountBusy.value = false
  }
}
</script>

<template>
  <ProviderAccountPanel
    :title="t('settingsDetail.providerAccounts', { provider: providerAuthId })" :actions="actions" :rows="rows"
    :disabled="busy || accountBusy" :select="select" :select-label="poolOnly ? (activateLabel || t('settingsDetail.setGlobalDefaultAccount')) : undefined" :remove="remove"
    :summary="status ? t(rows.length ? 'settingsDetail.accountsConfigured' : 'settingsDetail.noAccounts') : undefined"
    :detail="status?.planType" :hint="panelHint"
    :message="syncMessage" :error="appErrorMessage(accountError || error || status?.error)"
  >
    <template v-if="oauthEnabled && loginLink" #details>
      <strong>{{ t('settingsContent.official.oauthUrl') }}</strong>
      <FormTextInput
        ref="loginUrlField"
        class="oauth-login-url"
        :model-value="loginLink.url"
        :aria-label="t('settingsContent.official.oauthUrl')"
        readonly
        @focus="loginUrlField?.select()"
      />
      <ActionButton compact type="button" @click="copyLoginUrl">{{ t('settingsContent.official.copyUrl') }}</ActionButton>
      <a :href="loginLink.url" target="_blank" rel="noopener noreferrer">{{ t('settingsContent.official.openOAuth') }}</a>
      <ActionButton v-if="loginLink.manualCode" compact type="button" @click="emit('submitLoginCode')">
        {{ t('settingsContent.official.pasteCode') }}
      </ActionButton>
      <small v-if="codexOAuth">{{ t('settingsContent.official.signInOnHost') }}</small>
      <small v-if="loginCopyMessage" role="status">{{ loginCopyMessage }}</small>
    </template>
    <template v-else-if="!oauthEnabled && addingKey" #details>
      <form class="api-key-account-form" @submit.prevent="addApiKey">
        <label>
          <span>{{ t('provider.accountName') }}</span>
          <FormTextInput v-model="alias" compact autocomplete="off" />
        </label>
        <label>
          <span>{{ t('provider.accountIdentity') }}</span>
          <FormTextInput v-model="identity" compact autocomplete="off" />
        </label>
        <label>
          <span>{{ t('settingsDetail.keyValue') }}</span>
          <FormTextInput v-model="apiKey" compact type="password" autocomplete="new-password" />
        </label>
        <ActionButton compact type="submit" :disabled="accountBusy">{{ t('common.add') }}</ActionButton>
      </form>
    </template>
    <template v-if="codexOAuth && !poolOnly" #row-actions="{ row }">
      <ActionButton v-if="row.id !== status?.activeAccountId" compact :disabled="busy || accountBusy"
        @click="setGlobalDefault(row.id)">{{ t('settingsDetail.setGlobalDefaultAccount') }}</ActionButton>
    </template>
    <template v-if="codexOAuth" #row-details="{ row }">
      <CodexAccountQuota :account-id="row.id" :revision="quotaRevision" />
    </template>
  </ProviderAccountPanel>
</template>

<style scoped>
.oauth-login-url, .api-key-account-form { flex: 1 0 100%; }
.api-key-account-form {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr)) auto;
  align-items: end;
  gap: 8px;
  margin-block: 6px;
}

.api-key-account-form label { display: grid; min-width: 0; gap: 4px; }

.api-key-account-form button { justify-self: start; }

.api-key-account-form .form-text-input {
  min-width: 0;
}

@container (max-width: 540px) {
  .api-key-account-form {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>

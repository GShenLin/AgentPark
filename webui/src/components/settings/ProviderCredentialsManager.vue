<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { importLocalCodexAccount, syncLocalCodexCredentials } from '../../codexCredentialSyncApi'
import { t } from '../../i18n'
import { findNativeAccountForOAuthProvider } from '../../nativeAccountApi'
import {
  activateProviderAccount,
  addProviderApiKeyAccount,
  deleteProviderAccount,
  type CodexAuthStatus,
  type ProviderStoredAccount,
} from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import FormTextInput from '../FormTextInput.vue'
import CodexAccountQuota from './CodexAccountQuota.vue'
import ProviderCustomEndpointsSection from './ProviderCustomEndpointsSection.vue'
import { peerModelId, usePeerModelDevices } from './peerModelDevices'
import ProviderOAuthLoginCard from './ProviderOAuthLoginCard.vue'
import {
  officialApiBaseUrl,
  type ProviderCredentialActivation,
} from './providerOfficialEndpoints'

const props = defineProps<{
  providerType?: string
  providerAuthId: string
  authMode?: string
  authAccountId?: string
  baseUrl?: string
  legacyApiKey?: string
  oauthSupported: boolean
  poolOnly?: boolean
  busy: boolean
  status: CodexAuthStatus | null
  error: string
  loginLink: { url: string; manualCode: boolean } | null
  syncHandler?: (accountId?: string) => Promise<CodexAuthStatus>
  importHandler?: () => Promise<CodexAuthStatus>
  syncLabel?: string
  importLabel?: string
  poolActivateHandler?: (account: ProviderStoredAccount) => Promise<CodexAuthStatus>
  hintText?: string
}>()

const emit = defineEmits<{
  login: []
  submitLoginCode: []
  status: [value: CodexAuthStatus]
  activate: [selection: ProviderCredentialActivation]
  clearAccount: []
  syncBaseUrl: [baseUrl: string]
  manageAccounts: [accountId: string]
}>()

const actionBusy = ref(false)
const localError = ref('')
const syncMessage = ref('')
const addingOfficialKey = ref(false)
const officialKeyAlias = ref('')
const officialKeyValue = ref('')
const quotaRevision = ref(0)
let contextRevision = 0

const allAccounts = computed(() => props.status?.accounts ?? [])
const customEndpoints = computed(() => props.status?.customEndpoints ?? [])
const officialOAuthAccounts = computed(() =>
  allAccounts.value.filter(account => account.kind === 'oauth'),
)
const officialApiKeys = computed(() =>
  allAccounts.value.filter(account => account.kind === 'api_key' && !account.endpointId),
)
const officialEntries = computed(() => [
  ...officialOAuthAccounts.value,
  ...officialApiKeys.value,
])
const officialApiUrl = computed(() => officialApiBaseUrl(props.providerType || props.providerAuthId))
const isCodexProvider = computed(() => props.providerAuthId === 'openai')
const directory = usePeerModelDevices()
const showDevices = computed(() => (props.providerType || props.providerAuthId) === 'openai')
watch(() => showDevices.value && (peerModelId(props.baseUrl || '')
  || customEndpoints.value.some(item => peerModelId(item.baseUrl))), active => {
  if (active) void directory.refresh()
}, { immediate: true })
const managedNativeAccount = computed(() => (
  props.poolOnly ? null : (findNativeAccountForOAuthProvider(props.providerAuthId) ?? null)
))
const showSyncAction = computed(() => Boolean(props.syncHandler) || isCodexProvider.value)
const showImportAction = computed(() => Boolean(props.importHandler) || isCodexProvider.value)

const activeAccountId = computed(() => {
  if (props.poolOnly) {
    const active = allAccounts.value.find(item => item.active)
    if (active) return active.id
    const fallbackId = props.status?.activeAccountId || ''
    return allAccounts.value.some(item => item.id === fallbackId) ? fallbackId : ''
  }
  const mode = props.authMode || 'api_key'
  const boundId = props.authAccountId || ''
  if (['codex', 'oauth'].includes(mode)) {
    if (boundId && officialOAuthAccounts.value.some(item => item.id === boundId)) return boundId
    return officialOAuthAccounts.value.find(item => item.active)?.id ?? ''
  }
  if (mode === 'api_key' && boundId) {
    if (allAccounts.value.some(item => item.id === boundId && item.kind === 'api_key')) return boundId
  }
  return ''
})

const hasLegacyAliasActive = computed(() => (
  !props.poolOnly
  && (props.authMode || 'api_key') === 'api_key'
  && !activeAccountId.value
  && Boolean((props.legacyApiKey || '').trim())
))

const displayError = computed(() => appErrorMessage(localError.value || props.error || props.status?.error))

watch(() => [props.providerAuthId, props.providerType], () => {
  contextRevision += 1
  localError.value = ''
  syncMessage.value = ''
  addingOfficialKey.value = false
  officialKeyAlias.value = ''
  officialKeyValue.value = ''
}, { flush: 'sync' })

function accountLabel(account: ProviderStoredAccount): string {
  return account.alias || account.identity || account.id
}

async function syncLocalCredentials(importAccount: boolean) {
  if (actionBusy.value || props.busy) return
  const revision = contextRevision
  actionBusy.value = true
  localError.value = ''
  syncMessage.value = ''
  try {
    const targetAccountId = (
      !props.poolOnly && ['codex', 'oauth'].includes(props.authMode || '') ? props.authAccountId : undefined
    ) || officialOAuthAccounts.value.find(item => item.active)?.id || props.status?.activeAccountId
    const nextStatus = importAccount
      ? (props.importHandler ? await props.importHandler() : (await importLocalCodexAccount()).status)
      : (props.syncHandler ? await props.syncHandler(targetAccountId) : (await syncLocalCodexCredentials(targetAccountId)).status)
    if (revision !== contextRevision) return
    emit('status', nextStatus)
    quotaRevision.value += 1
    if (props.importHandler || props.syncHandler) {
      syncMessage.value = importAccount ? t('settingsDetail.localCliImported') : t('settingsDetail.localCliSynced')
    } else {
      syncMessage.value = importAccount ? t('provider.codexImportedHint') : t('provider.codexSyncedHint')
    }
  } catch (error) {
    if (revision === contextRevision) localError.value = String((error as Error)?.message || error)
  } finally {
    actionBusy.value = false
  }
}

function toggleAddOfficialKey() {
  addingOfficialKey.value = !addingOfficialKey.value
  localError.value = ''
  if (!addingOfficialKey.value) {
    officialKeyAlias.value = ''
    officialKeyValue.value = ''
  }
}

async function submitOfficialApiKey() {
  const key = officialKeyValue.value.trim()
  if (!key) {
    localError.value = t('provider.apiKeyRequired')
    return
  }
  actionBusy.value = true
  localError.value = ''
  try {
    const alias = officialKeyAlias.value.trim()
    const next = await addProviderApiKeyAccount(props.providerAuthId, {
      apiKey: key,
      alias,
      identity: alias,
      activate: false,
    })
    emit('status', next)
    addingOfficialKey.value = false
    officialKeyAlias.value = ''
    officialKeyValue.value = ''
  } catch (error) {
    localError.value = String((error as Error)?.message || error)
  } finally {
    actionBusy.value = false
  }
}

async function activateInPool(account: ProviderStoredAccount) {
  if (actionBusy.value || props.busy) return
  const revision = contextRevision
  actionBusy.value = true
  localError.value = ''
  syncMessage.value = ''
  try {
    const next = props.poolActivateHandler
      ? await props.poolActivateHandler(account)
      : await activateProviderAccount(props.providerAuthId, account.id)
    if (revision !== contextRevision) return
    emit('status', next)
    syncMessage.value = account.kind === 'oauth' && props.poolActivateHandler
      ? t('settingsDetail.appliedToLocalCli')
      : t('settingsDetail.globalDefaultAccountUpdated')
  } catch (error) {
    if (revision === contextRevision) localError.value = String((error as Error)?.message || error)
  } finally {
    actionBusy.value = false
  }
}

function activateOfficialEntry(account: ProviderStoredAccount) {
  if (props.poolOnly) {
    void activateInPool(account)
    return
  }
  if (account.kind === 'oauth') {
    emit('activate', { kind: 'oauth', accountId: account.id, authProvider: props.providerAuthId })
    return
  }
  emit('activate', {
    kind: 'api_key',
    accountId: account.id,
    authProvider: props.providerAuthId,
    baseUrl: officialApiUrl.value || props.baseUrl || '',
  })
}

function activateCustomKey(payload: { accountId: string; baseUrl: string }) {
  if (props.poolOnly) {
    const account = allAccounts.value.find(item => item.id === payload.accountId)
    if (account) void activateInPool(account)
    return
  }
  emit('activate', {
    kind: 'api_key',
    accountId: payload.accountId,
    authProvider: props.providerAuthId,
    baseUrl: payload.baseUrl,
  })
}

async function removeAccount(accountId: string) {
  actionBusy.value = true
  localError.value = ''
  try {
    const next = await deleteProviderAccount(props.providerAuthId, accountId)
    emit('status', next)
    if (!props.poolOnly && props.authAccountId === accountId) emit('clearAccount')
  } catch (error) {
    localError.value = String((error as Error)?.message || error)
  } finally {
    actionBusy.value = false
  }
}

function handleCustomEndpointUpdated(payload: { endpointId: string; baseUrl: string }) {
  if (props.poolOnly) return
  const active = allAccounts.value.find(item => item.id === activeAccountId.value)
  if (active && active.endpointId === payload.endpointId) emit('syncBaseUrl', payload.baseUrl)
}

function handleCustomAccountRemoved(accountId: string) {
  if (!props.poolOnly && props.authAccountId === accountId) emit('clearAccount')
}

function handleCustomEndpointRemoved(removedAccountIds: string[]) {
  if (!props.poolOnly && props.authAccountId && removedAccountIds.includes(props.authAccountId)) {
    emit('clearAccount')
  }
}
</script>

<template>
  <div class="credentials-manager">
    <section class="credential-section official-credentials-section" :aria-label="t('provider.officialCredentialsTitle')">
      <header class="credential-section__head">
        <div class="credential-section__title-group">
          <h4 class="credential-section__title">{{ t('provider.officialCredentialsTitle') }}</h4>
          <span v-if="officialApiUrl" class="credential-url-badge">{{ officialApiUrl }}</span>
        </div>
        <div class="credential-section__actions">
          <ActionButton
            v-if="oauthSupported"
            compact
            type="button"
            data-action="oauth-login"
            :disabled="busy || actionBusy"
            @click="emit('login')"
          >
            {{ officialOAuthAccounts.length
              ? t('settingsDetail.addOAuthAccount')
              : t('settingsDetail.loginProvider', { provider: providerAuthId }) }}
          </ActionButton>
          <ActionButton
            compact
            type="button"
            data-action="add-official-key"
            :disabled="busy || actionBusy"
            @click="toggleAddOfficialKey"
          >
            {{ addingOfficialKey ? t('common.cancel') : t('provider.addOfficialApiKey') }}
          </ActionButton>
          <ActionButton
            v-if="showSyncAction"
            compact
            type="button"
            data-action="sync-local"
            :disabled="busy || actionBusy"
            :title="isCodexProvider ? t('settingsDetail.syncCodexHint') : undefined"
            @click="syncLocalCredentials(false)"
          >
            {{ syncLabel || t('settingsDetail.syncCodex') }}
          </ActionButton>
          <ActionButton
            v-if="showImportAction"
            compact
            type="button"
            data-action="import-local"
            :disabled="busy || actionBusy"
            @click="syncLocalCredentials(true)"
          >
            {{ importLabel || t('settingsDetail.importCodex') }}
          </ActionButton>
          <ActionButton
            v-if="managedNativeAccount"
            compact
            type="button"
            data-action="manage-cli-accounts"
            :disabled="busy || actionBusy"
            @click="emit('manageAccounts', managedNativeAccount.id)"
          >
            {{ t('settingsDetail.manageAccountsEntry', { label: managedNativeAccount.label }) }}
          </ActionButton>
        </div>
      </header>

      <small v-if="hintText" class="credential-empty">{{ hintText }}</small>
      <div v-if="hasLegacyAliasActive" class="credential-notice credential-notice--legacy">
        {{ t('provider.legacyAliasNotice', { alias: legacyApiKey || '', baseUrl: directory.describe(baseUrl || officialApiUrl || '-') }) }}
      </div>
      <div v-if="syncMessage" class="credential-notice" role="status">{{ syncMessage }}</div>
      <div v-if="displayError" class="credential-notice credential-notice--error" role="alert">{{ displayError }}</div>

      <ProviderOAuthLoginCard
        v-if="loginLink"
        :login-link="loginLink"
        :is-codex-provider="isCodexProvider"
        @submit-login-code="emit('submitLoginCode')"
      />

      <form v-if="addingOfficialKey" class="credential-inline-form" data-form="add-official-key" @submit.prevent="submitOfficialApiKey">
        <label>
          <span>{{ t('provider.keyLabelOptional') }}</span>
          <FormTextInput v-model="officialKeyAlias" compact autocomplete="off" :placeholder="t('provider.keyLabelPlaceholder')" />
        </label>
        <label>
          <span>{{ t('settingsDetail.keyValue') }}</span>
          <FormTextInput v-model="officialKeyValue" compact type="password" autocomplete="new-password" placeholder="sk-..." />
        </label>
        <div class="credential-inline-form__actions">
          <ActionButton compact variant="primary" type="submit" :disabled="busy || actionBusy">{{ t('common.add') }}</ActionButton>
        </div>
      </form>

      <div v-if="officialEntries.length" class="credential-list">
        <div
          v-for="account in officialEntries"
          :key="account.id"
          class="credential-row"
          :class="{ 'credential-row--active': activeAccountId === account.id }"
          :data-account-id="account.id"
          :data-account-kind="account.kind"
        >
          <div class="credential-row__info">
            <span class="credential-row__name">{{ accountLabel(account) }}</span>
            <span class="credential-kind-badge" :class="account.kind === 'oauth' ? 'credential-kind-badge--oauth' : 'credential-kind-badge--api'">
              {{ account.kind === 'oauth' ? 'OAuth' : 'API Key' }}
            </span>
            <span v-if="!poolOnly && account.kind === 'oauth' && account.active" class="credential-row__meta">
              {{ t('settingsDetail.globalActiveAccount') }}
            </span>
          </div>
          <div class="credential-row__actions">
            <span v-if="activeAccountId === account.id" class="credential-active-pill" data-state="active">
              {{ t('provider.credentialActive') }}
            </span>
            <ActionButton
              v-else
              compact
              type="button"
              data-action="activate"
              :disabled="busy || actionBusy"
              @click="activateOfficialEntry(account)"
            >
              {{ t('provider.activateCredential') }}
            </ActionButton>
            <DangerButton type="button" data-action="remove" :disabled="busy || actionBusy" @click="removeAccount(account.id)">
              {{ t('common.remove') }}
            </DangerButton>
          </div>
          <CodexAccountQuota v-if="isCodexProvider && account.kind === 'oauth'" :account-id="account.id" :revision="quotaRevision" />
        </div>
      </div>
      <p v-else class="credential-empty">{{ t('provider.officialCredentialsEmpty') }}</p>
    </section>

    <ProviderCustomEndpointsSection
      :key="providerAuthId"
      :directory="showDevices ? directory : undefined"
      :provider-auth-id="providerAuthId"
      :endpoints="customEndpoints"
      :accounts="allAccounts"
      :active-account-id="activeAccountId"
      :disabled="busy || actionBusy"
      @status="emit('status', $event)"
      @activate="activateCustomKey"
      @endpoint-updated="handleCustomEndpointUpdated"
      @account-removed="handleCustomAccountRemoved"
      @endpoint-removed="handleCustomEndpointRemoved"
    />
  </div>
</template>

<style scoped src="./providerCredentials.css"></style>

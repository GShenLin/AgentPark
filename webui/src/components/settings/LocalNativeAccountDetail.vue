<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import {
  applyLocalCliAccount,
  BUILTIN_NATIVE_ACCOUNTS,
  getLocalCodexQuota,
  getLocalNativeAccount,
  importLocalCliAccount,
  startLocalCliLogin,
  syncLocalCliCredentials,
  type LocalCliAccountStatus,
  type LocalCliSyncResult,
  type LocalCodexQuotaResult,
  type LocalCodexQuotaWindow,
} from '../../nativeAccountApi'
import {
  activateProviderAccount,
  getProviderLimits,
  type CodexAuthStatus,
  type ProviderLimitDocument,
  type ProviderStoredAccount,
} from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import AccountCliManagementSection from './AccountCliManagementSection.vue'
import AntigravityNativeAccount from './AntigravityNativeAccount.vue'
import OfficialAccountModelsSection from './OfficialAccountModelsSection.vue'
import ProviderCredentialsManager from './ProviderCredentialsManager.vue'
import SettingsFieldGroup from './SettingsFieldGroup.vue'
import { useCodexOfficialAuth } from './useCodexOfficialAuth'

const props = defineProps<{
  accountId: string
  discoveryLimits?: ProviderLimitDocument | null
  discoveryBusyIds?: string[]
  discoveryErrors?: Record<string, string>
}>()

const emit = defineEmits<{
  openNode: [target: { graphId: string; nodeId: string }]
  'accounts-changed': []
  'refresh-models': [providerId: string]
}>()

const descriptor = computed(() =>
  BUILTIN_NATIVE_ACCOUNTS.find(item => item.id === props.accountId)
  ?? { id: props.accountId, label: props.accountId, summary: '', harnesses: [] },
)
const isAntigravity = computed(() => props.accountId === 'antigravity')
const isWorkBuddy = computed(() => props.accountId === 'workbuddy_cli')
const storeProviderId = computed(() => descriptor.value.storeProviderId || '')
const oauthSupported = computed(() => Boolean(descriptor.value.oauthProviderId))
const cliLoginSupported = computed(() => Boolean(descriptor.value.cliLoginSupported))
const localCliSyncSupported = computed(() => Boolean(descriptor.value.localCliSyncSupported))
const poolHint = computed(() => {
  if (props.accountId === 'codex') return t('settingsDetail.codexPoolHint')
  if (props.accountId === 'ark_cli') return t('settingsDetail.arkPoolHint')
  if (props.accountId === 'doubao_cli') return t('settingsDetail.doubaoCliPoolHint')
  if (oauthSupported.value) return t('settingsDetail.oauthPoolHint')
  return t('settingsDetail.localCliPoolHint')
})

const {
  status: oauthStatus,
  busy: oauthBusy,
  error: oauthError,
  loadStatus: loadOAuthStatus,
  beginLogin: beginOAuthLogin,
  loginLink: oauthLoginLink,
  submitManualCode: submitOAuthLoginCode,
  setStatus: setOAuthStatus,
} = useCodexOfficialAuth()

const activeStoredAccountId = computed(() => {
  if (!storeProviderId.value) return ''
  const active = (oauthStatus.value?.accounts ?? []).find(a => a.kind === 'oauth' && a.active)
  return active?.id ?? ''
})
const officialProviderId = computed(() => (
  String(oauthStatus.value?.modelSettings?.officialProviderId || '').trim()
  || (storeProviderId.value ? `official:${storeProviderId.value}` : '')
))
const localLimits = ref<ProviderLimitDocument | null>(null)
const officialLimit = computed(() => {
  const id = officialProviderId.value
  if (!id) return null
  return (props.discoveryLimits || localLimits.value)?.providers?.[id] || null
})
const officialRefreshBusy = computed(() => Boolean(
  officialProviderId.value && props.discoveryBusyIds?.includes(officialProviderId.value),
))
const officialRefreshError = computed(() => (
  officialProviderId.value ? (props.discoveryErrors?.[officialProviderId.value] || '') : ''
))

function officialConnectionSignature(next: CodexAuthStatus | null | undefined): string {
  const ms = next?.modelSettings
  if (!ms?.officialProviderId || !ms.hasActiveAccount) return ''
  return JSON.stringify([
    ms.officialProviderId,
    next?.activeAccountId || '',
    ms.activeAuthMode || '',
    ms.activeBaseUrl || '',
    ms.modelsUrlOverride || '',
  ])
}

async function loadLocalLimits() {
  if (props.discoveryLimits !== undefined) return
  try {
    localLimits.value = await getProviderLimits()
  } catch {
    localLimits.value = null
  }
}

function triggerOfficialModelRefresh() {
  const id = officialProviderId.value
  if (!id || !oauthStatus.value?.modelSettings?.hasActiveAccount) return
  emit('refresh-models', id)
}

const status = ref<LocalCliAccountStatus | null>(null)
const loading = ref(false)
const loadError = ref('')
const quota = ref<LocalCodexQuotaResult | null>(null)
const quotaBusy = ref(false)
const quotaError = ref('')
const applyBusy = ref(false)
const applyMessage = ref('')
const applyError = ref('')
const cliLoginBusy = ref(false)
const cliLoginCommand = ref('')
let accountRevision = 0

let statusAbort: AbortController | null = null
let quotaAbort: AbortController | null = null

async function loadStatus() {
  statusAbort?.abort()
  quotaAbort?.abort()
  quota.value = null
  quotaError.value = ''
  applyMessage.value = ''
  applyError.value = ''
  cliLoginCommand.value = ''
  if (isAntigravity.value) {
    status.value = null
    loadError.value = ''
    loading.value = false
    return
  }
  const controller = new AbortController()
  statusAbort = controller
  loading.value = true
  loadError.value = ''
  try {
    const next = await getLocalNativeAccount(props.accountId, controller.signal)
    if (!controller.signal.aborted) {
      status.value = next
    }
  } catch (cause) {
    if (!controller.signal.aborted) {
      status.value = null
      loadError.value = cause instanceof Error ? cause.message : String(cause)
    }
  } finally {
    if (statusAbort === controller) loading.value = false
  }
}

async function refreshAccountState() {
  await Promise.all([
    loadStatus(),
    storeProviderId.value ? loadOAuthStatus(storeProviderId.value) : Promise.resolve(),
  ])
}

async function queryCodexQuota() {
  if (quotaBusy.value) return
  quotaAbort?.abort()
  const controller = new AbortController()
  quotaAbort = controller
  quotaBusy.value = true
  quotaError.value = ''
  try {
    const result = await getLocalCodexQuota(controller.signal)
    if (!controller.signal.aborted) {
      quota.value = result
    }
  } catch (cause) {
    if (!controller.signal.aborted) {
      quotaError.value = cause instanceof Error ? cause.message : String(cause)
    }
  } finally {
    if (quotaAbort === controller) quotaBusy.value = false
  }
}

function handleOAuthStatus(next: CodexAuthStatus) {
  setOAuthStatus(next)
  emit('accounts-changed')
}

function handleModelSettingsStatus(next: CodexAuthStatus) {
  setOAuthStatus(next)
  emit('accounts-changed')
}

let observedStoreProvider = ''
let observedConnectionSig = ''
watch(
  oauthStatus,
  (next) => {
    const provider = storeProviderId.value
    if (!provider || !next) return
    const nextSig = officialConnectionSignature(next)
    if (observedStoreProvider !== provider) {
      observedStoreProvider = provider
      observedConnectionSig = nextSig
      return
    }
    if (nextSig && nextSig !== observedConnectionSig) {
      observedConnectionSig = nextSig
      emit('accounts-changed')
      const id = next.modelSettings?.officialProviderId
      if (id) emit('refresh-models', id)
      return
    }
    observedConnectionSig = nextSig
  },
)

function consumeLocalSyncResult(result: LocalCliSyncResult): CodexAuthStatus {
  status.value = result.localAccount
  loadError.value = ''
  quota.value = null
  quotaError.value = ''
  applyMessage.value = ''
  applyError.value = ''
  return result.status
}

async function importCurrentTarget(): Promise<CodexAuthStatus> {
  return consumeLocalSyncResult(await importLocalCliAccount(props.accountId))
}

async function syncCurrentTarget(accountId?: string): Promise<CodexAuthStatus> {
  return consumeLocalSyncResult(await syncLocalCliCredentials(props.accountId, accountId))
}

async function applyCurrentTarget(targetAccountId: string): Promise<CodexAuthStatus> {
  return consumeLocalSyncResult(await applyLocalCliAccount(props.accountId, targetAccountId))
}

async function activatePoolAccount(account: ProviderStoredAccount): Promise<CodexAuthStatus> {
  if (account.kind === 'oauth' && localCliSyncSupported.value) {
    return applyCurrentTarget(account.id)
  }
  return activateProviderAccount(storeProviderId.value, account.id)
}

async function writeActiveAccountToLocal() {
  if (applyBusy.value || !activeStoredAccountId.value) return
  applyBusy.value = true
  applyMessage.value = ''
  applyError.value = ''
  try {
    const result = await applyLocalCliAccount(props.accountId, activeStoredAccountId.value)
    setOAuthStatus(consumeLocalSyncResult(result))
    applyMessage.value = t('settingsDetail.writtenToLocalCli')
  } catch (cause) {
    applyError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    applyBusy.value = false
  }
}

async function launchLocalCliLogin() {
  if (cliLoginBusy.value || !cliLoginSupported.value) return
  const revision = accountRevision
  cliLoginBusy.value = true
  cliLoginCommand.value = ''
  applyMessage.value = ''
  applyError.value = ''
  try {
    const result = await startLocalCliLogin(props.accountId)
    if (revision !== accountRevision) return
    if ('kind' in result) {
      if (result.kind === 'manual') cliLoginCommand.value = result.command
      applyMessage.value = t(result.kind === 'manual'
        ? 'settingsDetail.workbuddyManualLogin'
        : 'settingsDetail.workbuddyTerminalOpened')
    } else {
      status.value = result.localAccount
      setOAuthStatus(result.status)
      applyMessage.value = result.message || t('settingsDetail.localCliLoginStarted')
    }
  } catch (cause) {
    if (revision === accountRevision) applyError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    if (revision === accountRevision) cliLoginBusy.value = false
  }
}

function windowLabel(window: LocalCodexQuotaWindow) {
  const seconds = window.windowSeconds
  if (!seconds) return window.id === 'primary_window' ? '主要额度' : '次要额度'
  if (seconds % 86400 === 0) return `${seconds / 86400} 天`
  if (seconds % 3600 === 0) return `${seconds / 3600} 小时`
  if (seconds % 60 === 0) return `${seconds / 60} 分钟`
  return `${seconds} 秒`
}

watch(() => props.accountId, () => {
  accountRevision++
  observedStoreProvider = ''
  observedConnectionSig = ''
  cliLoginBusy.value = false
  status.value = null
  void loadStatus()
  void loadOAuthStatus(storeProviderId.value)
  void loadLocalLimits()
}, { immediate: true })

onBeforeUnmount(() => {
  accountRevision++
  statusAbort?.abort()
  quotaAbort?.abort()
})
</script>

<template>
  <section class="native-account-detail settings-split__detail">
    <header class="native-account-head">
      <div class="native-account-title">
        <h3>{{ descriptor.label }}</h3>
        <span class="native-account-badge">
          {{ oauthSupported ? t('settingsDetail.unifiedAccountBadge') : t('settingsDetail.nativeAccountBadge') }}
        </span>
      </div>
      <p class="native-account-desc">
        {{ isWorkBuddy ? t('settingsDetail.workbuddyAccountHint') : oauthSupported
          ? t('settingsDetail.unifiedAccountHint')
          : (storeProviderId ? t('settingsDetail.localCliAccountHint') : t('settingsDetail.nativeAccountHint')) }}
      </p>
    </header>

    <SettingsFieldGroup v-if="isAntigravity" :title="t('settingsDetail.agyAccount')" expanded>
      <AntigravityNativeAccount />
    </SettingsFieldGroup>

    <SettingsFieldGroup v-if="descriptor.harnesses.length" :title="t('settingsDetail.cliManagementTitle')" expanded>
      <AccountCliManagementSection
        v-for="harness in descriptor.harnesses"
        :key="harness.id"
        :harness-id="harness.id"
        :title="harness.titleKey ? t(harness.titleKey) : undefined"
        @changed="refreshAccountState"
        @open-node="emit('openNode', $event)"
      />
    </SettingsFieldGroup>

    <SettingsFieldGroup
      v-if="storeProviderId"
      :title="t('settingsDetail.oauthAccountPoolTitle')"
      expanded
    >
      <ProviderCredentialsManager
        :key="storeProviderId"
        pool-only
        :oauth-supported="oauthSupported"
        :provider-auth-id="storeProviderId"
        :busy="oauthBusy || applyBusy"
        :status="oauthStatus"
        :error="oauthError"
        :login-link="oauthSupported && oauthLoginLink?.provider === storeProviderId ? oauthLoginLink : null"
        :sync-handler="localCliSyncSupported ? syncCurrentTarget : undefined"
        :import-handler="localCliSyncSupported ? importCurrentTarget : undefined"
        :sync-label="t('settingsDetail.syncLocalCli')"
        :import-label="t('settingsDetail.importLocalCli')"
        :pool-activate-handler="activatePoolAccount"
        :hint-text="localCliSyncSupported ? poolHint : undefined"
        @login="beginOAuthLogin(storeProviderId)"
        @submit-login-code="submitOAuthLoginCode(storeProviderId)"
        @status="handleOAuthStatus"
      />
    </SettingsFieldGroup>

    <SettingsFieldGroup
      v-if="storeProviderId && oauthStatus?.modelSettings?.officialProviderId"
      :title="t('provider.officialModelsTitle')"
      expanded
    >
      <OfficialAccountModelsSection
        :store-provider-id="storeProviderId"
        :model-settings="oauthStatus?.modelSettings"
        :limit="officialLimit"
        :refresh-busy="officialRefreshBusy"
        :refresh-error="officialRefreshError"
        @status="handleModelSettingsStatus"
        @refresh="triggerOfficialModelRefresh"
      />
    </SettingsFieldGroup>

    <template v-if="!isAntigravity">
      <SettingsFieldGroup
        :title="t('settingsDetail.nativeAccountStatus')"
        :expanded="!storeProviderId || Boolean(status?.loggedIn)"
      >
        <div class="native-status-card">
          <div class="native-status-actions">
            <ActionButton compact type="button" :disabled="loading || applyBusy || cliLoginBusy" @click="refreshAccountState">
              {{ loading ? t('settingsContent.quota.checking') : t('settingsDetail.agyRefresh') }}
            </ActionButton>
            <ActionButton
              v-if="cliLoginSupported"
              compact
              type="button"
              :disabled="loading || applyBusy || cliLoginBusy || oauthBusy || (isWorkBuddy && status?.cliInstalled === false)"
              @click="launchLocalCliLogin"
            >
              {{ t(isWorkBuddy ? 'settingsDetail.workbuddyOpenLogin' : 'settingsDetail.launchLocalCliLogin') }}
            </ActionButton>
            <ActionButton
              v-if="localCliSyncSupported && storeProviderId && activeStoredAccountId"
              compact
              type="button"
              :disabled="loading || applyBusy || cliLoginBusy || oauthBusy"
              @click="writeActiveAccountToLocal"
            >
              {{ t('settingsDetail.writeCurrentToLocalCli') }}
            </ActionButton>
          </div>

          <p v-if="loadError" role="alert" class="native-error">{{ appErrorMessage(loadError) }}</p>
          <p v-else-if="loading && !status" class="native-muted">{{ t('settingsDetail.nativeLoading') }}</p>

          <dl v-else-if="status" class="native-kv">
            <dt>{{ t('settingsDetail.nativeCliStatus') }}</dt>
            <dd>{{ status.cliInstalled === null ? t('settingsDetail.nativeStateUnknown') : t(status.cliInstalled ? 'settingsDetail.nativeInstalled' : 'settingsDetail.nativeNotInstalled') }}</dd>

            <dt>{{ t(isWorkBuddy ? 'settingsDetail.workbuddyAcpStatus' : 'settingsDetail.nativeLoginStatus') }}</dt>
            <dd v-if="status.loggedIn === null">{{ t(status.cliInstalled === false ? 'settingsDetail.workbuddyAcpUnavailable' : 'settingsDetail.nativeStateUnknown') }}</dd>
            <dd v-else-if="isWorkBuddy">{{ t(status.loggedIn ? 'settingsDetail.workbuddyAcpReady' : 'settingsDetail.workbuddyAcpAuthRequired') }}</dd>
            <dd v-else>{{ t(status.loggedIn ? 'settingsDetail.nativeLoggedIn' : 'settingsDetail.nativeNotLoggedIn') }}</dd>

            <template v-if="status.account">
              <dt>{{ t('settingsDetail.nativeCurrentAccount') }}</dt>
              <dd><strong>{{ status.account }}</strong></dd>
            </template>

            <template v-if="status.plan">
              <dt>{{ t('settingsDetail.nativePlan') }}</dt>
              <dd>{{ status.plan }}</dd>
            </template>

            <template v-if="status.authMode">
              <dt>{{ t('settingsDetail.nativeAuthMode') }}</dt>
              <dd>{{ status.authMode }}</dd>
            </template>

            <template v-if="status.expiresAt">
              <dt>{{ t('settingsDetail.nativeExpiresAt') }}</dt>
              <dd :class="{ 'native-error': status.expired }">
                {{ new Date(status.expiresAt).toLocaleString() }}
                <span v-if="status.expired">（{{ t('settingsDetail.nativeExpired') }}）</span>
              </dd>
            </template>

            <template v-for="item in status.details" :key="`${item.label}:${item.value}`">
              <dt>{{ item.label }}</dt>
              <dd>{{ item.value }}</dd>
            </template>

            <template v-if="status.sourcePath">
              <dt>{{ t('settingsDetail.nativeSourcePath') }}</dt>
              <dd class="native-path">{{ status.sourcePath }}</dd>
            </template>
          </dl>

          <p v-if="status?.error" role="alert" class="native-error">{{ appErrorMessage(status.error) }}</p>
          <p v-if="applyMessage" role="status" class="native-muted">{{ applyMessage }}</p>
          <code v-if="cliLoginCommand" class="native-path">{{ cliLoginCommand }}</code>
          <p v-if="applyError" role="alert" class="native-error">{{ appErrorMessage(applyError) }}</p>
        </div>
      </SettingsFieldGroup>

      <SettingsFieldGroup v-if="status?.id === 'codex' && status.loggedIn" :title="t('settingsDetail.nativeUsageTitle')" expanded>
        <div class="native-status-card">
          <div class="native-status-actions">
            <ActionButton
              compact
              type="button"
              :disabled="quotaBusy || !status.supportsUsage"
              @click="queryCodexQuota"
            >
              {{ quotaBusy ? t('settingsContent.quota.checking') : t('settingsDetail.nativeQueryUsage') }}
            </ActionButton>
          </div>
          <small v-if="!status.supportsUsage" class="native-muted">
            {{ t('settingsDetail.nativeCodexUsageUnavailable') }}
          </small>
          <small v-if="quotaError" role="status" class="native-error">{{ appErrorMessage(quotaError) }}</small>
          <div v-if="quota" class="native-quota-windows">
            <template v-if="quota.windows.length">
              <div v-for="window in quota.windows" :key="window.id" class="native-quota-row">
                <strong>{{ windowLabel(window) }}</strong>
                <span>{{ t('settingsContent.quota.remaining') }} {{ window.remainingPercent }}%</span>
                <small v-if="window.resetsAt">
                  · {{ new Date(window.resetsAt * 1000).toLocaleString() }} {{ t('settingsContent.quota.resets') }}
                </small>
              </div>
            </template>
            <small v-else class="native-muted">{{ t('settingsContent.quota.noWindow') }}</small>
            <small class="native-muted">
              {{ t('settingsContent.quota.lastChecked') }} {{ new Date(quota.checkedAt * 1000).toLocaleString() }}
            </small>
          </div>
        </div>
      </SettingsFieldGroup>
    </template>
  </section>
</template>

<style scoped src="./LocalNativeAccountDetail.css"></style>

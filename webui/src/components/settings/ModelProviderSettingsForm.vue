<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import SettingsFieldGroup from './SettingsFieldGroup.vue'
import SettingsDetailLayout from './SettingsDetailLayout.vue'
import { useSettingsDetail } from './settingsNavigation'
import { computed, onMounted, ref, watch } from 'vue'
import { getProviderLimits, type ProviderLimitDocument } from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import ExpandableTextarea from '../ExpandableTextarea.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import ModelProviderDirectory from './ModelProviderDirectory.vue'
import AndroidModelSignIn from './AndroidModelSignIn.vue'
import LocalNativeAccountDetail from './LocalNativeAccountDetail.vue'
import ProviderAuthFields from './ProviderAuthFields.vue'
import ProviderAccountModels from './ProviderAccountModels.vue'
import {
  accountModelDiscoveryBinding,
  providerModelDiscoveryKey,
  providersInDocument,
} from './useAccountModelDiscovery'
import DoubaoSpeechManagementPanel from './DoubaoSpeechManagementPanel.vue'
import { BUILTIN_NATIVE_ACCOUNTS } from '../../nativeAccountApi'
import { applyResponsesApiDefaults, createProviderTypeDrafts } from './providerConfigDefaults'
import { peerModelId } from './peerModelDevices'
import {
  normalizeProviderAuthId,
  oauthProviderForType,
  officialOAuthBaseUrl,
  type ProviderCredentialActivation,
} from './providerOfficialEndpoints'
import SupportModeMultiSelect from './SupportModeMultiSelect.vue'
import { useCodexOfficialAuth } from './useCodexOfficialAuth'
import { t } from '../../i18n'

const { detailOpen, openDetail, closeDetail } = useSettingsDetail()

const props = defineProps<{
  embeddedAndroid?: boolean
  data: Record<string, unknown>
  savedProviderIds?: string[]
  savedData?: Record<string, unknown>
  discoveryLimits?: ProviderLimitDocument | null
  discoveryBusyIds?: string[]
  discoveryErrors?: Record<string, string>
  saving?: boolean
}>()

const emit = defineEmits<{
  'update:data': [value: Record<string, unknown>]
  'provider-duplicated': [sourceProviderId: string, targetProviderId: string]
  'provider-id-changed': [previousProviderId: string, nextProviderId: string]
  'provider-deleted': [providerId: string]
  'refresh-models': [providerId: string]
  'provider-model-added': [providerId: string, modelId: string]
  'accounts-changed': []
  openNode: [target: { graphId: string; nodeId: string }]
}>()

const selectedProviderId = ref('')
const selectedNativeAccountId = ref('')
const nativeDirectoryEntries = computed(() => props.embeddedAndroid ? [] : [...BUILTIN_NATIVE_ACCOUNTS])
const connectionDrafts = createProviderTypeDrafts()
const editableProviderId = ref('')
const providerIdError = ref('')
const providerLimits = ref<ProviderLimitDocument | null>(null)
const limitWarning = ref('')
const addingModelId = ref(false)
const newModelId = ref('')
const modelIdError = ref('')
const pendingManualModelIds = ref<Record<string, string[]>>({})
const {
  status: codexAuthStatus,
  busy: codexAuthBusy,
  error: codexAuthError,
  loadStatus: loadCodexAuthStatus,
  beginLogin: beginOfficialLogin,
  loginLink: officialLoginLink,
  submitManualCode: submitOfficialLoginCode,
  setStatus: setProviderAuthStatus,
} = useCodexOfficialAuth()

const providers = computed<Record<string, Record<string, unknown>>>(() => {
  const value = props.data.providers
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, Record<string, unknown>>
    : {}
})

const providerIds = computed(() => {
  const preferredOrder = Array.isArray(props.data.providerOrder)
    ? props.data.providerOrder
    : props.savedProviderIds || []
  const knownIds = Object.keys(providers.value)
  const known = new Set(knownIds)
  return [...new Set([...preferredOrder, ...knownIds].filter(
    (id): id is string => typeof id === 'string' && known.has(id),
  ))]
})
const directoryEntries = computed(() => providerIds.value.map(id => ({
  id,
  summary: providerModelSummary(id) || String(providers.value[id]?.type || ''),
})))
const selectedProvider = computed(() => providers.value[selectedProviderId.value] || null)
const isDoubaoAudioProvider = computed(() => (
  String(selectedProvider.value?.type || '').trim().toLowerCase() === 'doubao'
  && Array.isArray(selectedProvider.value?.supportmode)
  && selectedProvider.value.supportmode.includes('audio_generation')
))
const selectedBinding = computed(() => accountModelDiscoveryBinding(selectedProvider.value))
const selectedDiscoveryKey = computed(() => providerModelDiscoveryKey(selectedProvider.value))
const savedDiscoveryKey = computed(() => providerModelDiscoveryKey(providersInDocument(props.savedData)[selectedProviderId.value]))
const discoveryNeedsSave = computed(() => (
  selectedDiscoveryKey.value === null
  || selectedDiscoveryKey.value !== savedDiscoveryKey.value
))
const selectedLimit = computed(() => {
  if (discoveryNeedsSave.value) return null
  return (props.discoveryLimits || providerLimits.value)?.providers?.[selectedProviderId.value] || null
})
const availableModelIds = computed(() => {
  const discovered = selectedLimit.value?.available_model_ids || []
  const pending = pendingManualModelIds.value[selectedProviderId.value] || []
  return [...new Set([...discovered, ...pending])]
})
const providerModelIds = computed(() => {
  const rawModels = selectedProvider.value?.models
  const rawModel = selectedProvider.value?.model
  const values = Array.isArray(rawModels)
    ? rawModels
    : Array.isArray(rawModel) ? rawModel : [rawModel]
  return [...new Set(values.map((value) => String(value || '').trim()).filter(Boolean))]
})
const activeLimitWarnings = computed(() => {
  const warnings: string[] = []
  const provider = selectedProvider.value
  if (!provider) return warnings
  for (const key of Object.keys(provider)) {
    const warning = unsupportedWarningFor(key, provider[key])
    if (warning && !warnings.includes(warning)) warnings.push(warning)
  }
  return warnings
})
const isOpenAIProvider = computed(() => stringValue('type').trim().toLowerCase() === 'openai')
const serviceTier = computed(() => (
  stringValue('serviceTier') || (booleanValue('fastMode') ? 'fast' : 'auto')
))
const oauthProviderType = computed(() => oauthProviderForType(stringValue('type')))
const officialAuthEnabled = computed(() => ['codex', 'oauth'].includes(stringValue('authMode')))
const providerAuthId = computed(() => normalizeProviderAuthId(stringValue('type'), stringValue('authProvider')))

watch(
  providerIds,
  (ids) => {
    if (selectedNativeAccountId.value) return
    if (!ids.includes(selectedProviderId.value)) {
      selectedProviderId.value = ids[0] || ''
      if (!selectedProviderId.value && nativeDirectoryEntries.value.length) {
        selectedNativeAccountId.value = nativeDirectoryEntries.value[0]!.id
      }
    }
  },
  { immediate: true },
)

function selectProvider(id: string) {
  selectedNativeAccountId.value = ''
  selectedProviderId.value = id
  openDetail()
}

function selectNativeAccount(id: string) {
  selectedNativeAccountId.value = id
  openDetail()
}

watch(
  selectedProviderId,
  (providerId) => {
    connectionDrafts.clear()
    editableProviderId.value = providerId
    providerIdError.value = ''
  },
  { immediate: true },
)

watch(
  [providerAuthId, selectedNativeAccountId],
  ([providerId, nativeId]) => {
    if (!props.embeddedAndroid && !nativeId && providerId) {
      void loadCodexAuthStatus(providerId)
    }
  },
  { immediate: true },
)

function cloneData() {
  const next = JSON.parse(JSON.stringify(props.data)) as Record<string, unknown>
  next.providerOrder = providerIds.value
  return next
}

function reorderProviders(ids: string[]) {
  const next = cloneData()
  next.providerOrder = ids
  emit('update:data', next)
}

function emitProvider(providerId: string, nextProvider: Record<string, unknown>) {
  if (nextProvider.type === 'openai' && peerModelId(String(nextProvider.baseUrl || ''))
    && nextProvider.baseUrl !== providers.value[providerId]?.baseUrl) {
    nextProvider.responsesApi = false
    delete nextProvider.responsesWebSocket
    delete nextProvider.serviceTier
    delete nextProvider.fastMode
  }
  const next = cloneData()
  const nextProviders = {
    ...(next.providers && typeof next.providers === 'object' && !Array.isArray(next.providers)
      ? next.providers as Record<string, Record<string, unknown>>
      : {}),
    [providerId]: nextProvider,
  }
  next.providers = nextProviders
  emit('update:data', next)
}

function parseTextList(value: string) {
  return value
    .split(/[\n,]/)
    .map((item) => item.trim())
    .filter(Boolean)
}

function textList(value: unknown) {
  if (!Array.isArray(value)) return ''
  return value.map((item) => String(item)).join('\n')
}

function listValue(key: string) {
  const value = selectedProvider.value?.[key]
  if (!Array.isArray(value)) return []
  return value.map((item) => String(item || '').trim()).filter(Boolean)
}

function stringValue(key: string) {
  return String(selectedProvider.value?.[key] ?? '')
}

function providerModelSummary(providerId: string) {
  const provider = providers.value[providerId]
  const model = Array.isArray(provider?.models) ? provider.models : provider?.model
  if (Array.isArray(model)) return model.map((value) => String(value || '').trim()).filter(Boolean).join(', ')
  return String(model || '').trim()
}

function booleanValue(key: string) {
  return selectedProvider.value?.[key] === true
}

function numberValue(key: string) {
  const value = selectedProvider.value?.[key]
  if (value === null || value === undefined || value === '') return ''
  return String(value)
}

function setProviderModels(modelIds: string[]) {
  if (!selectedProviderId.value || !selectedProvider.value) return
  const normalized = [...new Set(modelIds.map((value) => String(value || '').trim()).filter(Boolean))]
  const provider = { ...selectedProvider.value }
  delete provider.models
  if (normalized.length) provider.model = normalized
  else delete provider.model
  emitProvider(selectedProviderId.value, provider)
}

function updateProviderModel(index: number, value: string) {
  const next = [...providerModelIds.value]
  next[index] = value
  setProviderModels(next)
}

function removeProviderModel(index: number) {
  if (providerModelIds.value.length <= 1) return
  setProviderModels(providerModelIds.value.filter((_, itemIndex) => itemIndex !== index))
}

function openAddModelForm() {
  addingModelId.value = true
  newModelId.value = ''
  modelIdError.value = ''
}

function closeAddModelForm() {
  addingModelId.value = false
  newModelId.value = ''
  modelIdError.value = ''
}

function addModelId() {
  const providerId = selectedProviderId.value
  const modelId = newModelId.value.trim()
  if (!providerId || !modelId) {
    modelIdError.value = t('provider.modelIdRequired')
    return
  }
  if (!providerModelIds.value.includes(modelId)) {
    setProviderModels([...providerModelIds.value, modelId])
  }
  if (!availableModelIds.value.includes(modelId)) {
    pendingManualModelIds.value = {
      ...pendingManualModelIds.value,
      [providerId]: [...(pendingManualModelIds.value[providerId] || []), modelId],
    }
    emit('provider-model-added', providerId, modelId)
  }
  closeAddModelForm()
}

function setField(key: string, value: unknown) {
  if (!selectedProviderId.value || !selectedProvider.value) return
  if (key === 'type' && typeof value === 'string') {
    emitProvider(selectedProviderId.value, connectionDrafts.change(selectedProvider.value, value))
    return
  }
  const provider = { ...selectedProvider.value }
  limitWarning.value = unsupportedWarningFor(key, value)
  if (value === '' || value === null || value === undefined) {
    delete provider[key]
  } else {
    provider[key] = value
  }
  if (key === 'responsesApi' && value === true) {
    applyResponsesApiDefaults(provider)
  } else if (key === 'responsesApi' && value === false) {
    delete provider.serviceTier
    delete provider.fastMode
  } else if (key === 'serviceTier') {
    delete provider.fastMode
  }
  emitProvider(selectedProviderId.value, provider)
}

function activateCredential(selection: ProviderCredentialActivation) {
  if (!selectedProviderId.value || !selectedProvider.value) return
  const provider = { ...selectedProvider.value }
  const providerType = stringValue('type').trim().toLowerCase()
  delete provider.apiKey
  provider.authProvider = selection.authProvider
  provider.authAccountId = selection.accountId
  if (selection.kind === 'oauth') {
    provider.authMode = providerType === 'openai' ? 'codex' : 'oauth'
    const oauthBaseUrl = officialOAuthBaseUrl(providerType || selection.authProvider)
    if (oauthBaseUrl) provider.baseUrl = oauthBaseUrl
    if (providerType === 'openai') {
      provider.responsesApi = true
      applyResponsesApiDefaults(provider)
    }
  } else {
    provider.authMode = 'api_key'
    if (selection.baseUrl) provider.baseUrl = selection.baseUrl
  }
  emitProvider(selectedProviderId.value, provider)
}

function clearActiveAccount() {
  if (!selectedProviderId.value || !selectedProvider.value) return
  const provider = { ...selectedProvider.value }
  delete provider.authAccountId
  emitProvider(selectedProviderId.value, provider)
}

function disableOfficialAuthOnAndroid() {
  if (!selectedProviderId.value || !selectedProvider.value) return
  const provider = { ...selectedProvider.value }
  delete provider.authAccountId
  provider.authMode = 'api_key'
  delete provider.authProvider
  if (stringValue('type').trim().toLowerCase() === 'openai') delete provider.baseUrl
  emitProvider(selectedProviderId.value, provider)
}

function setNumberField(key: string, raw: string) {
  const text = String(raw || '').trim()
  setField(key, text ? Number(text) : '')
}

function authorizedProvider(id: string, config: Record<string, unknown>) {
  const bound = Object.entries(providers.value).find(([, p]) => config.authMode === 'chatgpt_plan'
    && p.authMode === config.authMode && p.authAccountId === config.authAccountId)
  if (bound) {
    const models = config.models as string[]
    emitProvider(bound[0], { ...bound[1], models, model: models.includes(String(bound[1].model)) ? bound[1].model : models[0] })
    selectProvider(bound[0])
    return
  }
  let nextId = id
  for (let i = 2; providerIds.value.includes(nextId); i++) nextId = id + '-' + i
  addProvider(nextId, config)
}

function addProvider(id: string, config?: Record<string, unknown>) {
  if (!id || providerIds.value.includes(id)) return
  const next = cloneData()
  next.providers = {
    ...providers.value,
    [id]: config ?? {
      type: 'openai',
      model: '',
      supportmode: ['chat'],
      private: false,
    },
  }
  next.providerOrder = [...providerIds.value, id]
  emit('update:data', next)
  selectedNativeAccountId.value = ''
  selectedProviderId.value = id
  openDetail()
}

function setProviderId(rawProviderId: string) {
  editableProviderId.value = rawProviderId
  const currentId = selectedProviderId.value
  const nextId = rawProviderId.trim()
  if (!currentId || !selectedProvider.value) return
  if (!nextId) {
    providerIdError.value = 'Provider ID is required.'
    return
  }
  if (nextId === currentId) {
    providerIdError.value = ''
    return
  }
  if (providerIds.value.includes(nextId)) {
    providerIdError.value = `Provider ID '${nextId}' already exists.`
    return
  }

  const next = cloneData()
  next.providers = Object.fromEntries(
    Object.entries(providers.value).map(([providerId, provider]) => (
      providerId === currentId ? [nextId, provider] : [providerId, provider]
    )),
  )
  next.providerOrder = providerIds.value.map(id => id === currentId ? nextId : id)
  const currentLimit = providerLimits.value?.providers?.[currentId]
  if (providerLimits.value && currentLimit) {
    const renamedLimit = JSON.parse(JSON.stringify(currentLimit)) as typeof currentLimit
    renamedLimit.provider_id = nextId
    const nextLimits = { ...providerLimits.value.providers }
    delete nextLimits[currentId]
    nextLimits[nextId] = renamedLimit
    providerLimits.value = { ...providerLimits.value, providers: nextLimits }
  }
  const currentPendingModels = pendingManualModelIds.value[currentId]
  if (currentPendingModels) {
    const nextPending = { ...pendingManualModelIds.value }
    nextPending[nextId] = currentPendingModels
    delete nextPending[currentId]
    pendingManualModelIds.value = nextPending
  }
  emit('update:data', next)
  emit('provider-id-changed', currentId, nextId)
  selectedProviderId.value = nextId
}

function normalizeProviderId() {
  editableProviderId.value = selectedProviderId.value
  providerIdError.value = ''
}

function duplicateProvider() {
  const sourceId = selectedProviderId.value
  const sourceProvider = selectedProvider.value
  if (!sourceId || !sourceProvider) return

  let duplicateId = `${sourceId}1`
  while (providerIds.value.includes(duplicateId)) {
    duplicateId += '1'
  }

  const next = cloneData()
  next.providers = {
    ...providers.value,
    [duplicateId]: JSON.parse(JSON.stringify(sourceProvider)) as Record<string, unknown>,
  }
  next.providerOrder = [...providerIds.value, duplicateId]
  const sourceLimit = providerLimits.value?.providers?.[sourceId]
  if (providerLimits.value && sourceLimit) {
    const duplicateLimit = JSON.parse(JSON.stringify(sourceLimit)) as typeof sourceLimit
    duplicateLimit.provider_id = duplicateId
    duplicateLimit.type = String(sourceProvider.type || duplicateLimit.type || '').trim()
    duplicateLimit.model = String(sourceProvider.model || duplicateLimit.model || '').trim()
    providerLimits.value = {
      ...providerLimits.value,
      providers: {
        ...providerLimits.value.providers,
        [duplicateId]: duplicateLimit,
      },
    }
  }
  const sourcePendingModels = pendingManualModelIds.value[sourceId] || []
  if (sourcePendingModels.length) {
    pendingManualModelIds.value = {
      ...pendingManualModelIds.value,
      [duplicateId]: [...sourcePendingModels],
    }
    for (const modelId of sourcePendingModels) {
      emit('provider-model-added', duplicateId, modelId)
    }
  }
  emit('update:data', next)
  emit('provider-duplicated', sourceId, duplicateId)
  selectedProviderId.value = duplicateId
}

function deleteProvider() {
  const id = selectedProviderId.value
  if (!id) return
  const next = cloneData()
  const nextProviders = { ...providers.value }
  delete nextProviders[id]
  const remainingIds = providerIds.value.filter(providerId => providerId !== id)
  next.providers = nextProviders
  next.providerOrder = remainingIds
  if (providerLimits.value?.providers?.[id]) {
    const nextLimits = { ...providerLimits.value.providers }
    delete nextLimits[id]
    providerLimits.value = { ...providerLimits.value, providers: nextLimits }
  }
  if (pendingManualModelIds.value[id]) {
    const nextPending = { ...pendingManualModelIds.value }
    delete nextPending[id]
    pendingManualModelIds.value = nextPending
  }
  emit('update:data', next)
  emit('provider-deleted', id)
  selectedProviderId.value = remainingIds[0] || ''
  if (!selectedProviderId.value && nativeDirectoryEntries.value.length) {
    selectedNativeAccountId.value = nativeDirectoryEntries.value[0]!.id
  }
}

function unsupportedWarningFor(key: string, value: unknown) {
  const limit = selectedLimit.value
  if (!limit) return ''
  if (!selectedBinding.value && limit.features?.access?.supported === false && limit.access_error) {
    return limit.access_error
  }
  if (key === 'responsesApi' || key === 'responsesReplayReasoningItems') {
    if (key !== 'responsesApi' && (value === '' || value === null || value === undefined)) return ''
    if (key === 'responsesApi' && value !== true) return ''
    return featureUnsupportedWarning('responses_api')
  }
  if (key === 'reasoningEffort') {
    const text = String(value || '').trim()
    if (!text) return ''
    return valueUnsupportedWarning('reasoning_effort', text)
  }
  if (key === 'thinking') {
    const text = String(value || '').trim()
    if (!text) return ''
    return valueUnsupportedWarning('thinking', text)
  }
  if (key === 'webSearchSources' || key === 'webSearchMaxKeyword' || key === 'webSearchLimit') {
    const hasValue = Array.isArray(value) ? value.length > 0 : value !== '' && value !== null && value !== undefined
    if (!hasValue) return ''
    return featureUnsupportedWarning('web_search')
  }
  return ''
}

function featureUnsupportedWarning(featureKey: string) {
  const feature = selectedLimit.value?.features?.[featureKey]
  if (!feature || feature.supported) return ''
  return unsupportedProviderField(featureKey, feature.reason)
}

function valueUnsupportedWarning(featureKey: string, value: string) {
  const feature = selectedLimit.value?.features?.[featureKey]
  const valueFeature = feature?.values?.[value]
  if (valueFeature && valueFeature.supported === false) {
    return unsupportedProviderField([featureKey, value].join('.'), valueFeature.reason)
  }
  if (feature && feature.supported === false) {
    return unsupportedProviderField(featureKey, feature.reason)
  }
  return ''
}

function unsupportedProviderField(field: string, reason?: string) {
  return t('settingsDetail.providerFeatureUnsupported', {
    field: [selectedProviderId.value, field].join('.'),
    reason: reason || t('settingsDetail.providerLimitUnsupported'),
  })
}

async function loadProviderLimits() {
  try {
    providerLimits.value = await getProviderLimits()
  } catch {
    providerLimits.value = null
  }
}

onMounted(() => {
  void loadProviderLimits()
})
</script>

<template>
  <SettingsDetailLayout class="provider-settings" :detail-open="detailOpen" @back="closeDetail">
    <template #list>
      <ModelProviderDirectory
        :entries="directoryEntries"
        :selected-id="selectedProviderId"
        :native-entries="nativeDirectoryEntries"
        :selected-native-id="selectedNativeAccountId"
        @select="selectProvider"
        @select-native="selectNativeAccount"
        @add="addProvider"
        @reorder="reorderProviders"
      >
        <AndroidModelSignIn v-if="embeddedAndroid" :account-id="stringValue('authMode') === 'chatgpt_plan' ? stringValue('authAccountId') : undefined" @authorized="authorizedProvider" />
      </ModelProviderDirectory>
    </template>

    <LocalNativeAccountDetail
      v-if="selectedNativeAccountId"
      :account-id="selectedNativeAccountId"
      :discovery-limits="discoveryLimits || providerLimits"
      :discovery-busy-ids="discoveryBusyIds"
      :discovery-errors="discoveryErrors"
      @accounts-changed="emit('accounts-changed')"
      @refresh-models="emit('refresh-models', $event)"
      @open-node="emit('openNode', $event)"
    />

    <section v-else-if="selectedProvider" class="provider-form settings-split__detail">
      <header class="form-head">
        <label class="provider-id-field">
          <span>{{ t('provider.id') }}</span>
          <FormTextInput
            :model-value="editableProviderId"
            :class="{ invalid: providerIdError }"
            autocomplete="off"
            spellcheck="false"
            @update:model-value="setProviderId($event)"
            @blur="normalizeProviderId"
          />
          <small v-if="providerIdError" class="field-error">{{ appErrorMessage(providerIdError) }}</small>
        </label>
        <div class="form-head-actions">
          <ActionButton v-if="embeddedAndroid && officialAuthEnabled" compact @click="disableOfficialAuthOnAndroid">{{ t('mobile.useApiKey') }}</ActionButton>
          <ActionButton compact @click="duplicateProvider">{{ t('provider.duplicate') }}</ActionButton>
          <DangerButton @click="deleteProvider">{{ t('common.delete') }}</DangerButton>
        </div>
      </header>

      <div v-if="limitWarning || activeLimitWarnings.length" class="limit-warning">
        <strong>{{ t('settingsDetail.limitSnapshot') }}</strong>
        <span>{{ limitWarning || activeLimitWarnings[0] }}</span>
      </div>

      <SettingsFieldGroup :title="t('settings.providerConnection')" expanded>
        <div class="form-grid">
          <ProviderAuthFields
            :embedded-android="embeddedAndroid"
            :key="JSON.stringify([selectedProviderId, providerAuthId])"
            :provider-type="stringValue('type')"
            :provider-auth-id="providerAuthId"
            :auth-mode="stringValue('authMode') || 'api_key'"
            :auth-account-id="stringValue('authAccountId')"
            :oauth-supported="Boolean(oauthProviderType)"
            :base-url="stringValue('baseUrl')"
            :api-key="stringValue('apiKey')"
            :x-api-key="stringValue('xApiKey')"
            :speech-access-key-id="stringValue('speechAccessKeyId')"
            :speech-secret-access-key="stringValue('speechSecretAccessKey')"
            :rtc-app-id="stringValue('rtcAppId')"
            :vertex-project="stringValue('vertexProject')"
            :vertex-location="stringValue('vertexLocation')"
            :google-credentials-path="stringValue('googleCredentialsPath')"
            :show-doubao-speech-auth="isDoubaoAudioProvider"
            :busy="codexAuthBusy"
            :status="codexAuthStatus"
            :error="codexAuthError"
            :login-link="officialLoginLink"
            @field="setField"
            @login="beginOfficialLogin(oauthProviderType || 'openai')"
            @submit-login-code="submitOfficialLoginCode(oauthProviderType || 'openai')"
            @status="setProviderAuthStatus"
            @activate="activateCredential"
            @clear-account="clearActiveAccount"
            @sync-base-url="setField('baseUrl', $event)"
            @manage-accounts="selectNativeAccount"
          />
        </div>
      </SettingsFieldGroup>

      <SettingsFieldGroup :title="t('provider.models')" expanded>
        <div class="model-field">
          <ProviderAccountModels
            v-if="selectedDiscoveryKey"
            :key="selectedProviderId"
            :needs-save="discoveryNeedsSave"
            :busy="Boolean(discoveryBusyIds?.includes(selectedProviderId))"
            :saving="saving"
            :error="discoveryErrors?.[selectedProviderId]"
            :limit="selectedLimit"
            :allowed-model-ids="providerModelIds"
            @refresh="emit('refresh-models', selectedProviderId)"
            @add="newModelId = $event; addModelId()"
          />
          <div class="model-allowlist">
            <div v-for="(modelId, modelIndex) in providerModelIds" :key="modelIndex" class="model-id-row">
              <FormTextInput
                :model-value="modelId"
                :placeholder="t('provider.modelId')"
                autocomplete="off"
                spellcheck="false"
                @update:model-value="updateProviderModel(modelIndex, $event)"
              />
              <ActionButton compact :disabled="providerModelIds.length <= 1" @click="removeProviderModel(modelIndex)">×</ActionButton>
            </div>
          </div>
          <span v-if="!providerModelIds.length" class="model-empty">{{ t('provider.noModels') }}</span>
          <div v-if="!addingModelId" class="model-add-actions">
            <ActionButton compact @click="openAddModelForm">{{ t('common.add') }}</ActionButton>
          </div>
          <div v-if="addingModelId" class="model-add-form">
            <FormTextInput
              v-model="newModelId"
              :placeholder="t('provider.modelId')"
              autocomplete="off"
              spellcheck="false"
              @keydown.enter.prevent="addModelId"
              @keydown.escape.prevent="closeAddModelForm"
            />
            <div class="model-add-actions">
              <ActionButton variant="primary" @click="addModelId">{{ t('common.add') }}</ActionButton>
              <ActionButton @click="closeAddModelForm">{{ t('common.cancel') }}</ActionButton>
            </div>
          </div>
          <small v-if="modelIdError" class="model-id-error">{{ appErrorMessage(modelIdError) }}</small>
          <small v-else>{{ t('provider.modelsHelp') }}</small>
        </div>
      </SettingsFieldGroup>

      <label class="provider-description">
        <span>{{ t('provider.description') }}</span>
        <ExpandableTextarea
          :model-value="stringValue('description')"
          :title="t('provider.description')"
          :aria-label="t('provider.description')"
          :rows="2"
          @update:model-value="setField('description', $event)"
        />
      </label>

      <SettingsFieldGroup :title="t('settings.providerLimits')" collapsed>
      <div class="form-grid">
        <label>
          <span>{{ t('provider.timeout') }}</span>
          <FormTextInput :model-value="numberValue('timeoutMs')" type="number" min="1" @update:model-value="setNumberField('timeoutMs', $event)" />
        </label>
        <label>
          <span>{{ t('provider.concurrency') }}</span>
          <FormTextInput :model-value="numberValue('concurrencyLimit')" type="number" min="1" :placeholder="t('provider.unlimited')" @update:model-value="setNumberField('concurrencyLimit', $event)" />
        </label>
        <label>
          <span>{{ t('provider.rpm') }}</span>
          <FormTextInput :model-value="numberValue('rpmLimit')" type="number" min="1" :placeholder="t('provider.unlimited')" @update:model-value="setNumberField('rpmLimit', $event)" />
        </label>
        <label>
          <span>{{ t('provider.tpm') }}</span>
          <FormTextInput :model-value="numberValue('tpmLimit')" type="number" min="1" :placeholder="t('provider.unlimited')" @update:model-value="setNumberField('tpmLimit', $event)" />
        </label>
        <label>
          <span>{{ t('provider.maxTokens') }}</span>
          <FormTextInput :model-value="numberValue('maxTokens')" type="number" min="1" @update:model-value="setNumberField('maxTokens', $event)" />
        </label>
        <label>
          <span>{{ t('provider.reasoningEffort') }}</span>
          <FormSelect :model-value="stringValue('reasoningEffort')" @change="setField('reasoningEffort', $event)">
            <option value="">{{ t('defaults.unset') }}</option>
            <option value="minimal">{{ t('settingsDetail.reasoningMinimum') }}</option>
            <option value="low">{{ t('settingsDetail.reasoningLow') }}</option>
            <option value="medium">{{ t('settingsDetail.reasoningMedium') }}</option>
            <option value="high">{{ t('settingsDetail.reasoningHigh') }}</option>
            <option value="xhigh">{{ t('settingsDetail.reasoningVeryHigh') }}</option>
            <option value="max">{{ t('settingsDetail.reasoningMaximum') }}</option>
            <option value="auto">{{ t('settingsDetail.automatic') }}</option>
          </FormSelect>
        </label>
        <label>
          <span>{{ t('provider.reasoningSummary') }}</span>
          <FormSelect :model-value="stringValue('reasoningSummary')" @change="setField('reasoningSummary', $event)">
            <option value="">{{ t('defaults.unset') }}</option>
            <option value="auto">{{ t('settingsDetail.automatic') }}</option>
            <option value="concise">{{ t('settingsDetail.concise') }}</option>
            <option value="detailed">{{ t('settingsDetail.detailed') }}</option>
            <option value="disabled">{{ t('settingsDetail.disabled') }}</option>
          </FormSelect>
        </label>
        <label>
          <span>{{ t('provider.thinking') }}</span>
          <FormSelect :model-value="stringValue('thinking')" @change="setField('thinking', $event)">
            <option value="">{{ t('defaults.unset') }}</option>
            <option value="enabled">{{ t('settingsDetail.enabled') }}</option>
            <option value="disabled">{{ t('settingsDetail.disabled') }}</option>
            <option value="auto">{{ t('settingsDetail.automatic') }}</option>
          </FormSelect>
        </label>
      </div>

      </SettingsFieldGroup>

      <DoubaoSpeechManagementPanel
        v-if="isDoubaoAudioProvider"
        :provider-id="selectedProviderId"
      />

      <SettingsFieldGroup :title="t('settings.providerProtocol')" collapsed>
      <div class="switch-grid">
        <label class="switch-field" :title="t('provider.privateHelp')"><span>{{ t('provider.private') }}</span><FormCheckbox :model-value="booleanValue('private')" @update:model-value="setField('private', $event)" /></label>
        <label class="switch-field"><span>{{ t('provider.responsesApi') }}</span><FormCheckbox :model-value="booleanValue('responsesApi')" :disabled="isOpenAIProvider && !!peerModelId(stringValue('baseUrl')) && !booleanValue('responsesApi')" @update:model-value="setField('responsesApi', $event)" /></label>
        <label v-if="booleanValue('responsesApi')" class="switch-field"><span>{{ t('provider.responsesWebSocket') }}</span><FormCheckbox :model-value="booleanValue('responsesWebSocket')" @update:model-value="setField('responsesWebSocket', $event)" /></label>
        <label class="switch-field"><span>{{ t('provider.replayReasoning') }}</span><FormCheckbox :model-value="booleanValue('responsesReplayReasoningItems')" @update:model-value="setField('responsesReplayReasoningItems', $event)" /></label>
        <label class="switch-field"><span>{{ t('provider.itemStreaming') }}</span><FormCheckbox :model-value="booleanValue('responsesItemLevelStreaming')" @update:model-value="setField('responsesItemLevelStreaming', $event)" /></label>
        <label v-if="isOpenAIProvider && booleanValue('responsesApi')">
          <span>{{ t('provider.serviceTier') }}</span>
          <FormSelect :model-value="serviceTier" @change="setField('serviceTier', $event)">
            <option value="auto">{{ t('provider.serviceTierAuto') }}</option>
            <option value="fast">{{ t('settingsDetail.fastTier') }}</option>
            <option value="ultrafast">{{ t('settingsDetail.ultrafastTier') }}</option>
          </FormSelect>
        </label>
      </div>

      </SettingsFieldGroup>
      <SettingsFieldGroup :title="t('settings.providerTools')" collapsed>
      <div class="form-grid">
        <label class="dropdown-field">
          <span>{{ t('provider.supportModes') }}</span>
          <SupportModeMultiSelect
            :selected-values="listValue('supportmode')"
            @update:selected-values="setField('supportmode', $event)"
          />
        </label>
        <label>
          <span>{{ t('provider.webSearchSources') }}</span>
          <ExpandableTextarea
            :model-value="textList(selectedProvider.webSearchSources)"
            :title="t('provider.webSearchSources')"
            :aria-label="t('provider.webSearchSources')"
            :rows="3"
            @update:model-value="setField('webSearchSources', parseTextList($event))"
          />
        </label>
        <label>
          <span>{{ t('provider.webSearchKeyword') }}</span>
          <FormTextInput :model-value="numberValue('webSearchMaxKeyword')" type="number" min="1" @update:model-value="setNumberField('webSearchMaxKeyword', $event)" />
        </label>
        <label>
          <span>{{ t('provider.webSearchLimit') }}</span>
          <FormTextInput :model-value="numberValue('webSearchLimit')" type="number" min="1" @update:model-value="setNumberField('webSearchLimit', $event)" />
        </label>
      </div>
      </SettingsFieldGroup>
    </section>
    <p v-else class="provider-empty">{{ t('provider.directoryEmpty') }}</p>
  </SettingsDetailLayout>
</template>

<style scoped src="./ModelProviderSettingsForm.css"></style>

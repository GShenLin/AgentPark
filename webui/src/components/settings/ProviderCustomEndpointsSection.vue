<script setup lang="ts">
import { ref } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import {
  addProviderApiKeyAccount,
  addProviderCustomEndpoint,
  deleteProviderAccount,
  deleteProviderCustomEndpoint,
  updateProviderCustomEndpoint,
  type CodexAuthStatus,
  type ProviderCustomEndpoint,
  type ProviderStoredAccount,
} from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import FormTextInput from '../FormTextInput.vue'
import ProviderEndpointAddress from './ProviderEndpointAddress.vue'
import type { PeerModelDirectory } from './peerModelDevices'

const props = defineProps<{
  providerAuthId: string
  directory?: PeerModelDirectory
  endpoints: ProviderCustomEndpoint[]
  accounts: ProviderStoredAccount[]
  activeAccountId: string
  disabled: boolean
}>()

const emit = defineEmits<{
  status: [value: CodexAuthStatus]
  activate: [payload: { accountId: string; baseUrl: string }]
  endpointUpdated: [payload: { endpointId: string; baseUrl: string }]
  accountRemoved: [accountId: string]
  endpointRemoved: [removedAccountIds: string[]]
}>()

const busy = ref(false)
const localError = ref('')

const addingEndpoint = ref(false)
const newEndpointUrl = ref('')
const newEndpointLabel = ref('')

const editingEndpointId = ref('')
const editEndpointUrl = ref('')
const editEndpointLabel = ref('')

const addingKeyForEndpointId = ref('')
const newKeyAlias = ref('')
const newKeyValue = ref('')

function endpointKeys(endpointId: string): ProviderStoredAccount[] {
  return props.accounts.filter(
    account => account.kind === 'api_key' && account.endpointId === endpointId,
  )
}

function keyDisplayName(account: ProviderStoredAccount): string {
  return account.alias || account.identity || account.id
}

function toggleAddEndpoint() {
  addingEndpoint.value = !addingEndpoint.value
  localError.value = ''
  if (!addingEndpoint.value) {
    newEndpointUrl.value = ''
    newEndpointLabel.value = ''
  }
}

function startEditEndpoint(endpoint: ProviderCustomEndpoint) {
  editingEndpointId.value = endpoint.id
  editEndpointUrl.value = endpoint.baseUrl
  editEndpointLabel.value = endpoint.label
  localError.value = ''
}

function cancelEditEndpoint() {
  editingEndpointId.value = ''
  editEndpointUrl.value = ''
  editEndpointLabel.value = ''
  localError.value = ''
}

function toggleAddKey(endpointId: string) {
  localError.value = ''
  if (addingKeyForEndpointId.value === endpointId) {
    addingKeyForEndpointId.value = ''
    newKeyAlias.value = ''
    newKeyValue.value = ''
    return
  }
  addingKeyForEndpointId.value = endpointId
  newKeyAlias.value = ''
  newKeyValue.value = ''
}

async function submitAddEndpoint() {
  const url = newEndpointUrl.value.trim()
  if (!url) {
    localError.value = t('provider.customEndpointUrlRequired')
    return
  }
  busy.value = true
  localError.value = ''
  try {
    const next = await addProviderCustomEndpoint(props.providerAuthId, {
      baseUrl: url,
      label: newEndpointLabel.value.trim(),
    })
    emit('status', next)
    addingEndpoint.value = false
    newEndpointUrl.value = ''
    newEndpointLabel.value = ''
  } catch (error) {
    localError.value = String((error as Error)?.message || error)
  } finally {
    busy.value = false
  }
}

async function submitEditEndpoint(endpointId: string) {
  const url = editEndpointUrl.value.trim()
  if (!url) {
    localError.value = t('provider.customEndpointUrlRequired')
    return
  }
  busy.value = true
  localError.value = ''
  try {
    const next = await updateProviderCustomEndpoint(props.providerAuthId, endpointId, {
      baseUrl: url,
      label: editEndpointLabel.value.trim(),
    })
    emit('status', next)
    const updated = (next.customEndpoints ?? []).find(item => item.id === endpointId)
    if (updated) {
      emit('endpointUpdated', { endpointId, baseUrl: updated.baseUrl })
    }
    cancelEditEndpoint()
  } catch (error) {
    localError.value = String((error as Error)?.message || error)
  } finally {
    busy.value = false
  }
}

async function removeEndpoint(endpoint: ProviderCustomEndpoint) {
  const removedIds = endpointKeys(endpoint.id).map(item => item.id)
  busy.value = true
  localError.value = ''
  try {
    const next = await deleteProviderCustomEndpoint(props.providerAuthId, endpoint.id)
    emit('status', next)
    if (addingKeyForEndpointId.value === endpoint.id) addingKeyForEndpointId.value = ''
    if (editingEndpointId.value === endpoint.id) cancelEditEndpoint()
    if (removedIds.length) emit('endpointRemoved', removedIds)
  } catch (error) {
    localError.value = String((error as Error)?.message || error)
  } finally {
    busy.value = false
  }
}

async function submitAddKey(endpoint: ProviderCustomEndpoint) {
  const key = newKeyValue.value.trim()
  if (!key) {
    localError.value = t('provider.apiKeyRequired')
    return
  }
  busy.value = true
  localError.value = ''
  try {
    const alias = newKeyAlias.value.trim()
    const next = await addProviderApiKeyAccount(props.providerAuthId, {
      apiKey: key,
      alias,
      identity: alias,
      endpointId: endpoint.id,
      activate: false,
    })
    emit('status', next)
    addingKeyForEndpointId.value = ''
    newKeyAlias.value = ''
    newKeyValue.value = ''
  } catch (error) {
    localError.value = String((error as Error)?.message || error)
  } finally {
    busy.value = false
  }
}

async function removeKey(accountId: string) {
  busy.value = true
  localError.value = ''
  try {
    const next = await deleteProviderAccount(props.providerAuthId, accountId)
    emit('status', next)
    emit('accountRemoved', accountId)
  } catch (error) {
    localError.value = String((error as Error)?.message || error)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="credential-section custom-endpoints-section" :aria-label="t('provider.customEndpointsTitle')">
    <header class="credential-section__head">
      <div class="credential-section__title-group">
        <h4 class="credential-section__title">{{ t('provider.customEndpointsTitle') }}</h4>
      </div>
      <div class="credential-section__actions">
        <ActionButton
          compact
          type="button"
          data-action="add-custom-endpoint"
          :disabled="disabled || busy"
          @click="toggleAddEndpoint"
        >
          {{ addingEndpoint ? t('common.cancel') : t('provider.addCustomEndpoint') }}
        </ActionButton>
      </div>
    </header>

    <div v-if="localError" class="credential-notice credential-notice--error" role="alert">
      {{ appErrorMessage(localError) }}
    </div>

    <form v-if="addingEndpoint" class="credential-inline-form" data-form="add-custom-endpoint" @submit.prevent="submitAddEndpoint">
      <ProviderEndpointAddress
        v-model="newEndpointUrl" :directory="directory" :disabled="disabled || busy"
        placeholder="https://example.com/v1"
      />
      <label>
        <span>{{ t('provider.customEndpointLabel') }}</span>
        <FormTextInput
          v-model="newEndpointLabel"
          compact
          autocomplete="off"
          :placeholder="t('provider.customEndpointLabelPlaceholder')"
        />
      </label>
      <div class="credential-inline-form__actions">
        <ActionButton compact variant="primary" type="submit" :disabled="disabled || busy">
          {{ t('common.add') }}
        </ActionButton>
      </div>
    </form>

    <div v-if="endpoints.length" class="custom-endpoint-list">
      <article
        v-for="endpoint in endpoints"
        :key="endpoint.id"
        class="custom-endpoint-card"
        :data-endpoint-id="endpoint.id"
      >
        <header class="custom-endpoint-card__head">
          <div class="custom-endpoint-card__identity">
            <span v-if="endpoint.label" class="custom-endpoint-card__label">{{ endpoint.label }}</span>
            <span class="custom-endpoint-card__url">{{ directory?.describe(endpoint.baseUrl) ?? endpoint.baseUrl }}</span>
          </div>
          <div class="custom-endpoint-card__actions">
            <ActionButton
              compact
              type="button"
              data-action="add-endpoint-key"
              :disabled="disabled || busy"
              @click="toggleAddKey(endpoint.id)"
            >
              {{ addingKeyForEndpointId === endpoint.id ? t('common.cancel') : t('provider.addEndpointKey') }}
            </ActionButton>
            <ActionButton
              compact
              type="button"
              data-action="edit-endpoint"
              :disabled="disabled || busy"
              @click="editingEndpointId === endpoint.id ? cancelEditEndpoint() : startEditEndpoint(endpoint)"
            >
              {{ editingEndpointId === endpoint.id ? t('common.cancel') : t('provider.editCustomEndpoint') }}
            </ActionButton>
            <DangerButton
              type="button"
              data-action="remove-endpoint"
              :disabled="disabled || busy"
              @click="removeEndpoint(endpoint)"
            >
              {{ t('common.remove') }}
            </DangerButton>
          </div>
        </header>

        <form
          v-if="editingEndpointId === endpoint.id"
          class="credential-inline-form"
          data-form="edit-custom-endpoint"
          @submit.prevent="submitEditEndpoint(endpoint.id)"
        >
          <ProviderEndpointAddress v-model="editEndpointUrl" :directory="directory" :disabled="disabled || busy" />
          <label>
            <span>{{ t('provider.customEndpointLabel') }}</span>
            <FormTextInput v-model="editEndpointLabel" compact autocomplete="off" />
          </label>
          <div class="credential-inline-form__actions">
            <ActionButton compact variant="primary" type="submit" :disabled="disabled || busy">
              {{ t('common.save') }}
            </ActionButton>
          </div>
        </form>

        <form
          v-if="addingKeyForEndpointId === endpoint.id"
          class="credential-inline-form"
          data-form="add-endpoint-key"
          @submit.prevent="submitAddKey(endpoint)"
        >
          <label>
            <span>{{ t('provider.keyLabelOptional') }}</span>
            <FormTextInput
              v-model="newKeyAlias"
              compact
              autocomplete="off"
              :placeholder="t('provider.keyLabelPlaceholder')"
            />
          </label>
          <label>
            <span>{{ t('settingsDetail.keyValue') }}</span>
            <FormTextInput
              v-model="newKeyValue"
              compact
              type="password"
              autocomplete="new-password"
              placeholder="sk-..."
            />
          </label>
          <div class="credential-inline-form__actions">
            <ActionButton compact variant="primary" type="submit" :disabled="disabled || busy">
              {{ t('common.add') }}
            </ActionButton>
          </div>
        </form>

        <div v-if="endpointKeys(endpoint.id).length" class="credential-list">
          <div
            v-for="account in endpointKeys(endpoint.id)"
            :key="account.id"
            class="credential-row"
            :class="{ 'credential-row--active': activeAccountId === account.id }"
            :data-account-id="account.id"
          >
            <div class="credential-row__info">
              <span class="credential-row__name">{{ keyDisplayName(account) }}</span>
              <span class="credential-kind-badge credential-kind-badge--api">API Key</span>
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
                :disabled="disabled || busy"
                @click="emit('activate', { accountId: account.id, baseUrl: endpoint.baseUrl })"
              >
                {{ t('provider.activateCredential') }}
              </ActionButton>
              <DangerButton
                type="button"
                data-action="remove"
                :disabled="disabled || busy"
                @click="removeKey(account.id)"
              >
                {{ t('common.remove') }}
              </DangerButton>
            </div>
          </div>
        </div>
        <p v-else class="credential-empty">{{ t('provider.customEndpointNoKeys') }}</p>
      </article>
    </div>
    <p v-else class="credential-empty">{{ t('provider.customEndpointsEmpty') }}</p>
  </section>
</template>

<style scoped src="./providerCredentials.css"></style>

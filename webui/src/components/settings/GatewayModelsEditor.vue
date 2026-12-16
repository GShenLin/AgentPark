<script setup lang="ts">
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import { gatewayProtocolOptions, isRealtimeRoute, type GatewayModelEditor } from './gatewayModelEditor'

const props = defineProps<{ editor: GatewayModelEditor; disabled: boolean }>()
const { groups, providerFor, addGroup, removeGroup, addModelId, removeModelId, changeSource, toggleProtocol,
  ordinaryProviders, realtimeProviders, realtimeChoices, canAddRealtime, addRealtimeGroup } = props.editor

function choices(group: typeof groups.value[number]) {
  return isRealtimeRoute(group.settings) ? realtimeChoices(group) : ordinaryProviders.value
}
</script>

<template>
  <section class="gateway-card">
    <div class="card-head model-head">
      <div>
        <h2>{{ t('gateway.publicModels') }}</h2>
        <p>{{ t('gateway.modelHelp') }}</p>
      </div>
      <div class="option-row">
        <ActionButton compact :disabled="disabled || !ordinaryProviders.length" @click="addGroup">{{ t('gateway.addProviderGroup') }}</ActionButton>
        <ActionButton compact :disabled="disabled || !canAddRealtime" @click="addRealtimeGroup">{{ t('gateway.addRealtime') }}</ActionButton>
      </div>
    </div>
    <div class="model-list">
      <p v-if="!realtimeProviders.length">{{ t('gateway.realtimeProviderRequired') }}</p>
      <fieldset v-for="(group, index) in groups" :key="group.key" class="model-form" :disabled="disabled">
        <legend>{{ isRealtimeRoute(group.settings) ? t('gateway.realtime') : t('gateway.providerGroup', { index: index + 1 }) }}</legend>
        <label>
          {{ t('settingsDetail.provider') }}
          <FormSelect v-model="group.settings.providerId" @change="changeSource(group)">
            <option v-if="!choices(group).some(item => item.id === group.settings.providerId)" :value="group.settings.providerId" disabled>
              {{ group.settings.providerId || t('gateway.selectProvider') }}
            </option>
            <option v-for="provider in choices(group)" :key="provider.id" :value="provider.id">
              {{ provider.id }}
            </option>
          </FormSelect>
        </label>
        <label class="enabled-field"><FormCheckbox v-model="group.settings.enabled" /> {{ t('gateway.enabled') }}</label>
        <div v-if="isRealtimeRoute(group.settings)" class="model-ids-field">
          <strong v-if="group.modelIds[0]?.value">{{ group.modelIds[0].value }}</strong>
          <p v-if="group.settings.providerId && !providerFor(group.settings)?.realtimeModel" class="gateway-feedback error">{{ t('gateway.realtimeProviderRequired') }}</p>
          <p>{{ t('gateway.realtimeHelp') }}</p>
        </div>
        <div v-else class="model-ids-field">
          <div class="model-ids-head">
            <strong>{{ t('settingsDetail.publicModelIds') }}</strong>
            <ActionButton compact @click="addModelId(group)">{{ t('gateway.addModelId') }}</ActionButton>
          </div>
          <p>{{ t('gateway.modelIdsHelp') }}</p>
          <div v-for="(entry, modelIndex) in group.modelIds" :key="entry.key" class="model-id-row">
            <FormTextInput v-model="entry.value" :aria-label="t('settingsDetail.publicModelId', { index: modelIndex + 1 })" placeholder="model-id" />
            <DangerButton compact :aria-label="t('gateway.removeModelId', { index: modelIndex + 1 })" @click="removeModelId(group, entry.key)">{{ t('common.delete') }}</DangerButton>
          </div>
          <p v-if="!group.modelIds.length">{{ t('gateway.emptyModelIds') }}</p>
        </div>
        <div v-if="!isRealtimeRoute(group.settings)" class="protocol-field">
          <span>{{ t('gateway.protocols') }}</span>
          <label v-for="option in gatewayProtocolOptions.filter((item) => providerFor(group.settings)?.protocols.includes(item.id))" :key="option.id">
            <FormCheckbox :model-value="group.settings.protocols.includes(option.id)" @update:model-value="toggleProtocol(group.settings, option.id, $event)" />
            {{ t(option.labelKey) }}
          </label>
        </div>
        <div class="form-actions">
          <DangerButton compact @click="removeGroup(group.key)">{{ t('gateway.removeProviderGroup') }}</DangerButton>
        </div>
      </fieldset>
      <p v-if="!groups.length" class="empty">{{ t('gateway.emptyModels') }}</p>
    </div>
  </section>
</template>

<style scoped src="./GatewaySettingsPanel.css"></style>

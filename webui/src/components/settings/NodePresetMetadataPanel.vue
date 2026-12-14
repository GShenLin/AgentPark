<script setup lang="ts">
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import ExpandableTextarea from '../ExpandableTextarea.vue'
import FormTextInput from '../FormTextInput.vue'

defineProps<{
  nodeTypeId: string
  saving: boolean
}>()

defineEmits<{
  format: []
}>()

const nodeName = defineModel<string>('nodeName', { required: true })
const description = defineModel<string>('description', { required: true })
const sourceGraphId = defineModel<string>('sourceGraphId', { required: true })
const sourceNodeId = defineModel<string>('sourceNodeId', { required: true })
const eventRulesContent = defineModel<string>('eventRulesContent', { required: true })
</script>

<template>
  <details class="config-field-group">
    <summary class="config-field-group-summary">{{ t('settingsDetail.presetMetadata') }}</summary>
    <div class="profile-metadata-content">
      <div class="profile-metadata-grid">
        <label>
          <span>{{ t('settingsDetail.nodeType') }}</span>
          <FormTextInput :model-value="nodeTypeId" readonly />
        </label>
        <label>
          <span>{{ t('settingsDetail.nodeName') }}</span>
          <FormTextInput v-model="nodeName" :placeholder="t('settingsDetail.optional')" />
        </label>
        <label class="profile-description-field">
          <span>{{ t('settingsDetail.description') }}</span>
          <ExpandableTextarea
            v-model="description"
            :title="t('settingsDetail.presetDescription')"
            :aria-label="t('settingsDetail.presetDescription')"
            :rows="3"
          />
        </label>
        <label>
          <span>{{ t('settingsDetail.sourceGraph') }}</span>
          <FormTextInput v-model="sourceGraphId" :placeholder="t('settingsDetail.optional')" />
        </label>
        <label>
          <span>{{ t('settingsDetail.sourceNode') }}</span>
          <FormTextInput v-model="sourceNodeId" :placeholder="t('settingsDetail.optional')" />
        </label>
      </div>
      <div class="profile-event-head">
        <div>
          <strong>{{ t('settingsDetail.eventRules') }}</strong>
          <span>{{ t('settingsDetail.eventRulesHint') }}</span>
        </div>
        <ActionButton compact :disabled="saving" @click="$emit('format')">{{ t('settings.format') }}</ActionButton>
      </div>
      <ExpandableTextarea
        v-model="eventRulesContent"
        :title="t('settingsDetail.eventRulesJson')"
        spellcheck="false"
        :aria-label="t('settingsDetail.eventRulesJson')"
        :rows="8"
        min-height="160px"
      />
    </div>
  </details>
</template>

<style scoped>
.profile-metadata-content {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 12px;
}

.profile-metadata-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}

.profile-description-field {
  grid-column: 1 / -1;
}

label {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

label > span {
  color: var(--text-primary);
  font-size: 12px;
  font-weight: 600;
}

.profile-event-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.profile-event-head > div {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.profile-event-head strong {
  color: var(--text-primary);
  font-size: 12px;
}

.profile-event-head span {
  color: var(--text-tertiary);
  font-size: 11px;
}

@media (max-width: 760px) {
  .profile-metadata-grid {
    grid-template-columns: 1fr;
  }
}
</style>

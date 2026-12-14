<script setup lang="ts">
import AgentInferenceProfileSelect from './AgentInferenceProfileSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import { t } from '../../i18n'

const props = defineProps<{ data: Record<string, unknown> }>()
const emit = defineEmits<{ 'update:data': [value: Record<string, unknown>] }>()

function setField(key: 'profile_id' | 'working_path', value: string) {
  emit('update:data', { ...props.data, [key]: value })
}
</script>

<template>
  <section class="companion-form">
    <label>
      <span>{{ t('settings.companionPreset') }}</span>
      <AgentInferenceProfileSelect :model-value="String(data.profile_id ?? '')"
        @update:model-value="setField('profile_id', $event)" />
    </label>
    <p>{{ t('settings.companionPresetHint') }}</p>
    <label>
      <span>{{ t('workspace.projectFolder') }}</span>
      <FormTextInput :model-value="String(data.working_path ?? '')"
        @update:model-value="setField('working_path', $event)" />
    </label>
  </section>
</template>

<style scoped>
.companion-form {
  display: grid;
  gap: 12px;
  min-width: 0;
  padding: 14px;
  border: 1px solid var(--settings-line, var(--border-subtle));
  border-radius: 10px;
  background: var(--settings-card, var(--bg-secondary));
}
label { display: grid; gap: 6px; min-width: 0; font-size: 13px; }
p { color: var(--settings-muted, var(--text-secondary)); font-size: 12px; line-height: 1.5; margin: -3px 0 2px; }
</style>

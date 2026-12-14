<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'

import {
  getPasteAgentConfig,
  listAgentProfiles,
  updatePasteAgentConfig,
  type AgentProfile,
} from '../../api'

const profiles = ref<AgentProfile[]>([])
const savedProfileId = ref('')
const selectedProfileId = ref('')
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const status = ref('')

const agentProfiles = computed(() => profiles.value.filter((profile) => profile.node_type_id === 'agent_node'))
const selectedProfileExists = computed(() => agentProfiles.value.some((profile) => profile.id === selectedProfileId.value))
const dirty = computed(() => selectedProfileId.value !== savedProfileId.value)

function profileLabel(profile: AgentProfile) {
  const name = String(profile.name || '').trim()
  return name && name !== profile.id ? `${name} (${profile.id})` : profile.id
}

async function reload() {
  if (loading.value || saving.value) return
  loading.value = true
  error.value = ''
  status.value = ''
  try {
    const [nextProfiles, config] = await Promise.all([
      listAgentProfiles(),
      getPasteAgentConfig(),
    ])
    profiles.value = nextProfiles
    savedProfileId.value = String(config.profile_id || '').trim()
    selectedProfileId.value = savedProfileId.value
  } catch (cause: any) {
    error.value = String(cause?.message || cause)
  } finally {
    loading.value = false
  }
}

async function refreshProfiles() {
  try {
    profiles.value = await listAgentProfiles()
  } catch (cause: any) {
    error.value = String(cause?.message || cause)
  }
}

async function save() {
  const profileId = selectedProfileId.value.trim()
  if (!profileId || saving.value || !selectedProfileExists.value) return
  saving.value = true
  error.value = ''
  status.value = ''
  try {
    const result = await updatePasteAgentConfig({ profile_id: profileId })
    savedProfileId.value = result.config.profile_id
    selectedProfileId.value = result.config.profile_id
    status.value = `Saved Profile: ${result.config.profile_id}`
  } catch (cause: any) {
    error.value = String(cause?.message || cause)
  } finally {
    saving.value = false
  }
}

onMounted(() => {
  void reload()
  window.addEventListener('agent-profiles-changed', refreshProfiles)
})

onBeforeUnmount(() => {
  window.removeEventListener('agent-profiles-changed', refreshProfiles)
})
</script>

<template>
  <section class="settings-group">
    <div class="group-head">
      <div>
        <h2>{{ t('settingsDetail.pasteAgent') }}</h2>
        <p>{{ t('settingsDetail.pasteAgentHelp') }}</p>
      </div>
      <div class="actions">
        <ActionButton compact :disabled="loading || saving" @click="reload">
          {{ t(loading ? 'common.loading' : 'settings.reload') }}
        </ActionButton>
        <ActionButton variant="primary" compact :disabled="loading || saving || !dirty || !selectedProfileExists" @click="save">
          {{ t(saving ? 'common.saving' : 'common.save') }}
        </ActionButton>
      </div>
    </div>

    <label>
      <span>{{ t('settingsDetail.profile') }}</span>
      <FormSelect v-model="selectedProfileId" :disabled="loading || saving || !agentProfiles.length">
        <option v-if="selectedProfileId && !selectedProfileExists" :value="selectedProfileId">
          {{ t('settingsDetail.missingProfile', { id: selectedProfileId }) }}
        </option>
        <option v-for="profile in agentProfiles" :key="profile.id" :value="profile.id">
          {{ profileLabel(profile) }}
        </option>
      </FormSelect>
      <small>{{ t('settingsDetail.pasteAgentProfileHint') }}</small>
    </label>

    <p v-if="!loading && !agentProfiles.length" class="message error">
      {{ t('settingsDetail.missingAgentPresets') }}
    </p>
    <p v-else-if="selectedProfileId && !selectedProfileExists" class="message error">
      {{ t('settingsDetail.deletedPastePreset') }}
    </p>
    <p v-if="error" class="message error">{{ appErrorMessage(error) }}</p>
    <p v-else-if="status" class="message status">{{ status }}</p>
  </section>
</template>

<style scoped>
.settings-group {
  border: 1px solid var(--settings-line, var(--border-subtle));
  border-radius: 8px;
  padding: 12px;
  background: var(--settings-card, var(--bg-secondary));
}

.group-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 10px;
}

h2 {
  margin: 0 0 5px;
  font-size: 15px;
}

.group-head p {
  margin: 0;
  color: var(--settings-muted, var(--text-secondary));
  font-size: 12px;
  line-height: 1.45;
}

.actions {
  display: flex;
  gap: 7px;
}

label {
  display: flex;
  flex-direction: column;
  gap: 5px;
  color: var(--settings-ink, var(--text-primary));
  font-size: 12px;
}

label small {
  color: var(--settings-muted, var(--text-secondary));
  line-height: 1.45;
}

.message {
  margin: 9px 0 0;
  font-size: 12px;
}

.message.error {
  color: var(--accent-red);
}

.message.status {
  color: var(--accent-green);
}

@media (max-width: 760px) {
  .group-head {
    flex-direction: column;
  }
}
</style>

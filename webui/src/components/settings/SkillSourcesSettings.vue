<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { ref } from 'vue'
import { configureSkillRoots, type SkillSource } from '../../skillsApi'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'

defineProps<{ sources: SkillSource[] }>()
const emit = defineEmits<{ changed: [] }>()
const path = ref('')
const busy = ref(false)
const error = ref('')
const removing = ref('')
async function change(operation: { action: 'add'; path: string } | { action: 'remove'; root_id: string }) {
  busy.value = true; error.value = ''
  try { await configureSkillRoots(operation); path.value = ''; removing.value = ''; emit('changed') }
  catch (e) { error.value = e instanceof Error ? e.message : String(e) }
  finally { busy.value = false }
}
</script>

<template>
  <details class="skill-source-settings">
    <summary>{{ t('settingsContent.skills.managePaths') }} {{ sources.length }} {{ t('settingsContent.skills.sourceCountUnit') }}</summary>
    <p class="skill-muted">{{ t('settingsContent.skills.sourceHelp') }}</p>
    <div v-for="source in sources" :key="source.id" class="skill-source-setting-row">
      <div><strong>{{ source.label }}</strong><p class="skill-path">{{ source.path }}</p><p v-if="source.error" class="skill-error">{{ appErrorMessage(source.error) }}</p><span v-else-if="!source.exists" class="skill-muted">{{ t('settingsContent.skills.directoryMissing') }}</span><span v-else class="skill-muted">{{ source.entries.filter(entry => entry.kind === 'skill').length }} {{ t('settingsContent.skills.countUnit') }}</span></div>
      <ActionButton v-if="source.kind === 'custom' && removing !== source.id" compact :disabled="busy" @click="removing = source.id">{{ t('settingsContent.skills.removePath') }}</ActionButton>
      <div v-if="removing === source.id"><p>{{ t('settingsContent.skills.removePathHelp') }}</p><div class="skill-actions"><ActionButton compact :disabled="busy" @click="removing = ''">{{ t('common.cancel') }}</ActionButton><ActionButton compact :disabled="busy" @click="change({ action: 'remove', root_id: source.id })">{{ t('settingsContent.skills.confirmRemove') }}</ActionButton></div></div>
    </div>
    <form class="skill-source-add" @submit.prevent="change({ action: 'add', path })"><label>{{ t('settingsContent.skills.addRoot') }}<FormTextInput v-model="path" required :disabled="busy" :placeholder="t('settingsContent.skills.rootExample')" /></label><ActionButton type="submit" :disabled="busy || !path.trim()">{{ busy ? t('common.saving') : t('settingsContent.skills.addPath') }}</ActionButton></form>
    <p v-if="error" class="skill-error" role="alert">{{ appErrorMessage(error) }}</p>
  </details>
</template>

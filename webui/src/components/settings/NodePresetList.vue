<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { createAgentProfileFolder, type AgentProfile } from '../../api'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import SelectionButton from '../SelectionButton.vue'

const props = defineProps<{
  profiles: AgentProfile[]
  createPreset: (name: string) => Promise<boolean>
  selectedProfileId: string
  loading: boolean
  disabled: boolean
}>()

defineEmits<{
  select: [profileId: string]
}>()

const folders = defineModel<string[]>('folders', { required: true })
const collapsed = reactive(new Set<string>())
type CreationKind = 'preset' | 'folder'
const naming = ref<CreationKind | null>(null)
const nameLabel = computed(() => t(naming.value === 'preset' ? 'settingsDetail.presetName' : 'settingsDetail.presetFolderName'))
const creating = ref(false)
const name = ref('')
const error = ref('')
const input = ref<InstanceType<typeof FormTextInput>>()

const groups = computed(() => {
  const members = new Map<string, AgentProfile[]>(folders.value.map(folder => [folder, []]))
  const ungrouped: AgentProfile[] = []
  for (const profile of props.profiles) {
    if (profile.folder) members.get(profile.folder)!.push(profile)
    else ungrouped.push(profile)
  }
  if (ungrouped.length) members.set('', ungrouped)
  return [...members.entries()]
})

watch(() => [props.selectedProfileId, props.profiles.find(profile => profile.id === props.selectedProfileId)?.folder] as const,
  ([, folder]) => { collapsed.delete(folder ?? '') },
)

function toggle(folder: string) {
  if (collapsed.has(folder)) collapsed.delete(folder)
  else collapsed.add(folder)
}

async function beginCreate(kind: CreationKind) {
  name.value = ''
  error.value = ''
  naming.value = kind
  await nextTick()
  input.value?.focus()
}

async function submitName() {
  const value = name.value.trim()
  if (!value || !naming.value || props.disabled || creating.value) return
  if (naming.value === 'folder' && folders.value.includes(value)) {
    error.value = t('settingsDetail.presetFolderExists')
    return
  }
  creating.value = true
  error.value = ''
  try {
    if (naming.value === 'preset') {
      if (await props.createPreset(value)) naming.value = null
      return
    }
    const folder = await createAgentProfileFolder(value)
    folders.value = [...new Set([...folders.value, folder.name])].sort((a, b) => a.localeCompare(b))
    collapsed.delete(folder.name)
    naming.value = null
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    creating.value = false
  }
}
</script>

<template>
  <aside class="settings-split__side" :aria-label="t('settings.presetList')">
    <div class="profile-list-head">
      <strong>{{ t('settings.presetList') }} <span>{{ profiles.length }}</span></strong>
      <div class="folder-actions">
        <ActionButton compact :disabled="loading || disabled || !!naming" @click="beginCreate('preset')">{{ t('settingsDetail.newPreset') }}</ActionButton>
        <ActionButton compact :disabled="loading || disabled || !!naming" @click="beginCreate('folder')">{{ t('settingsDetail.newPresetFolder') }}</ActionButton>
      </div>
    </div>
    <form v-if="naming" class="folder-form" @submit.prevent="submitName">
      <FormTextInput ref="input" v-model="name" compact :disabled="creating"
        :aria-label="nameLabel" :placeholder="nameLabel" />
      <div class="folder-actions">
        <ActionButton compact type="submit" :disabled="disabled || creating || !name.trim()">{{ t('common.create') }}</ActionButton>
        <ActionButton compact :disabled="creating" @click="naming = null">{{ t('common.cancel') }}</ActionButton>
      </div>
      <span v-if="error" role="alert">{{ appErrorMessage(error) }}</span>
    </form>
    <section v-for="[folder, members] in groups" :key="folder" class="profile-folder">
      <button type="button" class="folder-heading" :aria-expanded="!collapsed.has(folder)" @click="toggle(folder)">
        <span aria-hidden="true">{{ collapsed.has(folder) ? '▸' : '▾' }}</span>
        <strong>{{ folder || t('settingsDetail.ungroupedPresets') }}</strong>
        <span class="folder-count">{{ members.length }}</span>
      </button>
      <div v-if="!collapsed.has(folder)" class="folder-items">
        <SelectionButton v-for="profile in members" :key="profile.id" stacked class="settings-list-item"
          :active="profile.id === selectedProfileId" :disabled="loading || disabled" @click="$emit('select', profile.id)">
          <span class="profile-option-name" :title="profile.name || profile.id">{{ profile.name || profile.id }}</span>
        </SelectionButton>
        <span v-if="!members.length" class="empty-folder">{{ t('settingsDetail.emptyPresetFolder') }}</span>
      </div>
    </section>
    <div v-if="!loading && profiles.length === 0" class="profile-empty">
      {{ t('settingsDetail.noPresets') }}
    </div>
  </aside>
</template>

<style scoped>

.profile-list-head {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 6px 8px 12px;
  color: var(--text-secondary);
  font-size: 12px;
}

.profile-list-head span {
  color: var(--text-tertiary);
}

.profile-list-head .folder-actions { margin-left: auto; }
.folder-heading, .folder-actions { display: flex; align-items: center; gap: 6px; }
.folder-heading {
  width: 100%; padding: 8px 6px; border: 0; background: transparent;
  color: var(--text-secondary); cursor: pointer; text-align: left; font: inherit;
}
.folder-heading strong { min-width: 0; overflow-wrap: anywhere; }
.folder-count { margin-left: auto; color: var(--text-tertiary); font-size: 12px; }
.folder-items, .folder-form { display: grid; gap: 6px; padding: 3px 0 5px 12px; }
.folder-form { padding-left: 0; }
.folder-form [role="alert"] { color: var(--danger, #c33); }
.empty-folder { color: var(--text-tertiary); font-size: 12px; }

.profile-option-name {
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  color: inherit;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.profile-empty {
  padding: 24px 18px;
  color: var(--text-tertiary);
  font-size: 13px;
  line-height: 1.5;
}

</style>

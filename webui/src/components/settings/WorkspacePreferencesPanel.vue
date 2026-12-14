<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { onMounted, ref } from 'vue'
import { t } from '../../i18n'
import { listThemePresets, loadThemePreset, type ThemePresetInfo } from '../../settingsApi'
import { applyThemeConfig, orderThemePresets } from '../../theme'
import { mobileSkinChoices } from '../../mobileSkin'
import { chatFontSizes, progressDisplayModes, queueSendModes, updateWorkspacePreferences, workspacePreferences } from '../../workspacePreferences'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'

const emit = defineEmits<{ editSkin: []; busy: [value: boolean] }>()
const props = defineProps<{ phoneSkin?: boolean }>()
const preferences = workspacePreferences
const presets = ref<ThemePresetInfo[]>([])
const activeSkin = ref<string>(props.phoneSkin ? preferences.mobileSkin : '')
const selectedSkin = ref(activeSkin.value)
const busy = ref(false)
const skinError = ref('')
const preferenceError = ref('')

async function runSkin(action: () => Promise<void>, applying = false) {
  if (busy.value) return
  busy.value = true
  if (applying) emit('busy', true)
  skinError.value = ''
  try {
    await action()
  } catch (cause) {
    skinError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
    if (applying) emit('busy', false)
  }
}

function refreshSkins() {
  return runSkin(async () => {
    const catalog = await listThemePresets()
    presets.value = orderThemePresets(catalog.presets)
    activeSkin.value = catalog.active_preset_id
    selectedSkin.value = activeSkin.value
  })
}

function applySkin() {
  return runSkin(async () => {
    const id = selectedSkin.value
    if (props.phoneSkin) {
      const mobileSkin = mobileSkinChoices.find(choice => choice === id)
      if (!mobileSkin) return
      updateWorkspacePreferences({ mobileSkin })
      activeSkin.value = mobileSkin
      return
    }
    const skin = await loadThemePreset(id)
    applyThemeConfig(skin.data, skin.active_preset_id)
    activeSkin.value = skin.active_preset_id ?? id
    selectedSkin.value = activeSkin.value
  }, true)
}

function skinLabel(id: string) {
  if (id === 'computer') return t('preferences.skinFollowComputer')
  const key = 'themeSettings.preset.' + id
  const label = t(key)
  return label === key ? id : label
}

function update(changes: Parameters<typeof updateWorkspacePreferences>[0]) {
  preferenceError.value = ''
  try {
    updateWorkspacePreferences(changes)
  } catch (cause) {
    preferenceError.value = t('preferences.saveFailed', { error: appErrorMessage(cause) })
  }
}

onMounted(() => { if (!props.phoneSkin) void refreshSkins() })
</script>

<template>
  <div class="preferences" :class="{ 'phone-preferences': phoneSkin }">
    <section class="preferences-group" :aria-label="t('preferences.skin')">
      <h2>{{ t('preferences.skin') }}</h2>
      <div class="skin-controls">
        <FormSelect v-model="selectedSkin" :aria-label="t('preferences.skin')" :disabled="busy || (!phoneSkin && !presets.length)">
          <option v-for="id in phoneSkin ? mobileSkinChoices : presets.map(preset => preset.id)" :key="id" :value="id">{{ skinLabel(id) }}</option>
        </FormSelect>
        <ActionButton variant="primary" :disabled="busy || !selectedSkin || selectedSkin === activeSkin" @click="applySkin">
          {{ t('settings.apply') }}
        </ActionButton>
      </div>
      <p v-if="skinError" role="alert">{{ appErrorMessage(skinError) }} <ActionButton v-if="!phoneSkin" compact @click="refreshSkins">{{ t('common.refresh') }}</ActionButton></p>
      <ActionButton v-if="!phoneSkin" :disabled="busy" @click="emit('editSkin')">{{ t('preferences.advancedSkin') }}</ActionButton>
    </section>

    <section class="preferences-group" :aria-label="t('preferences.voice')">
      <h2>{{ t('preferences.voice') }}</h2>
      <label class="preference-toggle">
        <input type="checkbox" :checked="preferences.voiceEntry" @change="update({ voiceEntry: ($event.target as HTMLInputElement).checked })" />
        {{ t('preferences.voiceEntry') }}
      </label>
      <label class="preference-toggle">
        <input type="checkbox" :checked="preferences.startVoiceMuted" @change="update({ startVoiceMuted: ($event.target as HTMLInputElement).checked })" />
        {{ t('preferences.voiceMuted') }}
      </label>
    </section>

    <section class="preferences-group">
      <h2>{{ t('preferences.fontSize') }}</h2>
      <FormSelect :model-value="preferences.fontSize" :aria-label="t('preferences.fontSize')"
        @update:model-value="value => { const fontSize = chatFontSizes.find(size => size === value); if (fontSize) update({ fontSize }) }">
        <option v-for="size in chatFontSizes" :key="size" :value="size">{{ t('preferences.fontSize.' + size) }}</option>
      </FormSelect>
    </section>

    <section class="preferences-group" :aria-label="t('preferences.flow')">
      <h2>{{ t('preferences.flow') }}</h2>
      <label>
        {{ t('preferences.queue') }}
        <FormSelect :model-value="preferences.queueSend"
          @update:model-value="value => { const queueSend = queueSendModes.find(mode => mode === value); if (queueSend) update({ queueSend }) }">
          <option v-for="mode in queueSendModes" :key="mode" :value="mode">{{ t('preferences.queue.' + mode) }}</option>
        </FormSelect>
      </label>
      <label>
        {{ t('preferences.progress') }}
        <FormSelect :model-value="preferences.progress"
          @update:model-value="value => { const progress = progressDisplayModes.find(mode => mode === value); if (progress) update({ progress }) }">
          <option v-for="mode in progressDisplayModes" :key="mode" :value="mode">{{ t('preferences.progress.' + mode) }}</option>
        </FormSelect>
      </label>
    </section>
    <p v-if="preferenceError" role="alert">{{ appErrorMessage(preferenceError) }}</p>
  </div>
</template>

<style scoped>
.preferences { display: grid; gap: 12px; max-width: 640px; }
.preferences-group { display: grid; gap: 10px; border: 1px solid var(--border-light); border-radius: 12px; padding: 12px; }
h2 { margin: 0; font-size: 15px; }
label { display: grid; gap: 5px; }
.preference-toggle { display: flex; align-items: center; min-height: 36px; gap: 8px; }
.skin-controls { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; }
.preferences-group :is(select, button) { min-height: 40px; }
.phone-preferences { gap: 0; }
.phone-preferences .preferences-group { gap: 14px; padding: 16px 0; border: 0; border-radius: 0; }
.phone-preferences .preferences-group + .preferences-group { border-top: 1px solid var(--border-light); }
.phone-preferences .skin-controls { grid-template-columns: minmax(0, 1fr); gap: 12px; }
.phone-preferences .preferences-group :is(select, button), .phone-preferences .preference-toggle { min-height: 44px; }
p { margin: 0; overflow-wrap: anywhere; }
[role='alert'] { color: var(--ui-danger-text); }
</style>

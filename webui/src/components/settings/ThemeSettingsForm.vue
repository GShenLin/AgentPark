<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { uploadThemeAsset } from '../../settingsApi'
import { DEFAULT_THEME_PRESET_ID, orderThemePresets } from '../../theme'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import { clamp, isColorField, PALETTE_COLORS, parseColor, parseHexColor, rgbaCss, rgbaToHex } from './themeFieldColors'
import { useCompactSettings } from './settingsNavigation'

const props = defineProps<{
  data: Record<string, unknown>
  presets?: Array<{ id: string; path: string }>
  activePresetId?: string
}>()

const emit = defineEmits<{
  'update:data': [value: Record<string, unknown>]
  'load-preset': [presetId: string]
  'save-preset': [presetId: string]
  'refresh-presets': []
}>()

const selectedPanelId = ref('')
const selectedPresetId = ref('')
const savePresetId = ref('')
const imageFileInput = ref<HTMLInputElement | null>(null)
const pendingImageTarget = ref<{ groupId: string; key: string } | null>(null)
const assetUploadingKey = ref('')
const assetUploadError = ref<string | null>(null)
const compact = useCompactSettings()

const panels = computed<Record<string, Record<string, unknown>>>(() => {
  const value = props.data.panels
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, Record<string, unknown>>
    : {}
})

const panelIds = computed(() => Object.keys(panels.value))
const activePreset = computed(() => props.activePresetId?.trim() || DEFAULT_THEME_PRESET_ID)
const orderedPresets = computed(() => orderThemePresets(props.presets ?? []))
const selectedPanel = computed(() => panels.value[selectedPanelId.value] || null)
const selectedGroups = computed(() => {
  const panel = selectedPanel.value
  if (!panel) return []
  return Object.entries(panel)
    .filter(([, value]) => value && typeof value === 'object' && !Array.isArray(value))
    .map(([id, fields]) => ({
      id,
      fields: fields as Record<string, unknown>,
      entries: Object.entries(fields as Record<string, unknown>),
    }))
})

watch(
  panelIds,
  (ids) => {
    if (!ids.includes(selectedPanelId.value)) {
      selectedPanelId.value = ids[0] || ''
    }
  },
  { immediate: true },
)

watch(
  activePreset,
  (active) => {
    selectedPresetId.value = active
    if (!savePresetId.value) {
      savePresetId.value = active
    }
  },
  { immediate: true },
)

watch(
  () => props.presets,
  () => {
    const active = String(props.activePresetId || '').trim()
    if (active) selectedPresetId.value = active
  },
)

function cloneData() {
  return JSON.parse(JSON.stringify(props.data || {})) as Record<string, unknown>
}

function fieldText(groupId: string, key: string) {
  const group = selectedPanel.value?.[groupId]
  const fields = group && typeof group === 'object' && !Array.isArray(group)
    ? group as Record<string, unknown>
    : {}
  const value = fields[key]
  return value === null || value === undefined ? '' : String(value)
}

function panelSummary(panelId: string) {
  const background = panels.value[panelId]?.background
  if (!background || typeof background !== 'object' || Array.isArray(background)) return ''
  const item = background as Record<string, unknown>
  return String(item.image || item.color || '')
}

// Theme files can contain custom identifiers without a built-in translation.
function themeLabel(category: 'panel' | 'group' | 'field' | 'preset', id: string, fallback = id) {
  const key = `themeSettings.${category}.${id}`
  const label = t(key)
  return label === key ? fallback : label
}

function presetLabel(id: string) {
  const name = themeLabel('preset', id)
  return name === id ? id : t('themeSettings.presetName', { name, id })
}

function fieldLabel(groupId: string, id: string) {
  return themeLabel('field', `${groupId}.${id}`, themeLabel('field', id))
}

function colorPickerHex(groupId: string, key: string) {
  return rgbaToHex(parseColor(fieldText(groupId, key)) || { r: 2, g: 6, b: 23, a: 1 })
}

function colorOpacity(groupId: string, key: string) {
  const color = parseColor(fieldText(groupId, key))
  return Math.round((color?.a ?? 1) * 100)
}

function setColorFromPicker(groupId: string, key: string, hex: string) {
  const next = parseHexColor(hex)
  if (!next) return
  const current = parseColor(fieldText(groupId, key))
  setPanelField(groupId, key, rgbaCss({ ...next, a: current?.a ?? 1 }))
}

function setColorOpacity(groupId: string, key: string, value: string) {
  const current = parseColor(fieldText(groupId, key)) || { r: 2, g: 6, b: 23, a: 1 }
  const opacity = Number(value)
  const a = Number.isFinite(opacity) ? clamp(opacity, 0, 100) / 100 : current.a
  setPanelField(groupId, key, rgbaCss({ ...current, a }))
}

function setPaletteColor(groupId: string, key: string, hex: string) {
  const next = parseHexColor(hex)
  if (!next) return
  const current = parseColor(fieldText(groupId, key))
  setPanelField(groupId, key, rgbaCss({ ...next, a: current?.a ?? 1 }))
}

function setTransparent(groupId: string, key: string) {
  setPanelField(groupId, key, 'transparent')
}

function setPanelField(groupId: string, key: string, value: unknown) {
  const panelId = selectedPanelId.value
  if (!panelId) return
  const next = cloneData()
  const nextPanels = {
    ...(next.panels && typeof next.panels === 'object' && !Array.isArray(next.panels)
      ? next.panels as Record<string, unknown>
      : {}),
  }
  const panel = {
    ...(nextPanels[panelId] && typeof nextPanels[panelId] === 'object' && !Array.isArray(nextPanels[panelId])
      ? nextPanels[panelId] as Record<string, unknown>
      : {}),
  }
  const group = {
    ...(panel[groupId] && typeof panel[groupId] === 'object' && !Array.isArray(panel[groupId])
      ? panel[groupId] as Record<string, unknown>
      : {}),
  }
  if (value === '' || value === null || value === undefined) {
    delete group[key]
  } else {
    group[key] = value
  }
  panel[groupId] = group
  nextPanels[panelId] = panel
  next.panels = nextPanels
  emit('update:data', next)
}

function selectOptionsFor(key: string) {
  if (key === 'size') return ['', 'cover', 'contain', 'auto']
  if (key === 'repeat') return ['', 'no-repeat', 'repeat', 'repeat-x', 'repeat-y']
  if (key === 'blendMode') return ['', 'normal', 'multiply', 'screen', 'overlay', 'soft-light']
  return []
}

function inputValue(event: Event) {
  return (event.target as HTMLInputElement | HTMLSelectElement).value
}

function requestLoadPreset() {
  const presetId = String(selectedPresetId.value || '').trim()
  if (!presetId) return
  emit('load-preset', presetId)
}

function requestSavePreset() {
  const presetId = String(savePresetId.value || '').trim()
  if (!presetId) return
  emit('save-preset', presetId)
}

function openImagePicker(groupId: string, key: string) {
  if (assetUploadingKey.value) return
  pendingImageTarget.value = { groupId, key }
  assetUploadError.value = null
  if (imageFileInput.value) {
    imageFileInput.value.value = ''
    imageFileInput.value.click()
  }
}

async function handleImageFileChange(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  const target = pendingImageTarget.value
  input.value = ''
  if (!file || !target) return
  const uploadKey = `${target.groupId}.${target.key}`
  assetUploadingKey.value = uploadKey
  assetUploadError.value = null
  try {
    const uploaded = await uploadThemeAsset(file, activePreset.value)
    setPanelField(target.groupId, target.key, uploaded.asset_path)
  } catch (error) {
    assetUploadError.value = error instanceof Error ? error.message : String(error)
  } finally {
    assetUploadingKey.value = ''
    pendingImageTarget.value = null
  }
}
</script>

<template>
  <div class="theme-form" :class="{ 'theme-form-compact': compact }">
    <input
      ref="imageFileInput"
      class="hidden-file-input"
      type="file"
      accept="image/*"
      @change="handleImageFileChange"
    />
    <section class="settings-group preset-group">
      <div class="group-head">
        <div>
          <h2>{{ t('themeSettings.presets') }}</h2>
          <div class="preset-active">{{ t('themeSettings.activePreset', { preset: presetLabel(activePreset) }) }}</div>
        </div>
        <ActionButton compact @click="emit('refresh-presets')">{{ t('common.refresh') }}</ActionButton>
      </div>
      <div class="preset-grid">
        <label>
          <span>{{ t('themeSettings.loadPreset') }}</span>
          <div class="preset-row">
            <FormSelect v-model="selectedPresetId">
              <option v-for="preset in orderedPresets" :key="preset.id" :value="preset.id">
                {{ presetLabel(preset.id) }}
              </option>
            </FormSelect>
            <ActionButton compact :disabled="!selectedPresetId" @click="requestLoadPreset">{{ t('themeSettings.load') }}</ActionButton>
          </div>
        </label>
        <label>
          <span>{{ t('themeSettings.savePreset') }}</span>
          <div class="preset-row">
            <FormTextInput v-model="savePresetId" :placeholder="t('themeSettings.presetId')" />
            <ActionButton compact :disabled="!savePresetId" @click="requestSavePreset">{{ t('common.save') }}</ActionButton>
          </div>
        </label>
      </div>
    </section>

    <section class="settings-group">
      <div class="group-head">
        <h2>{{ t('themeSettings.panels') }}</h2>
      </div>

      <div class="theme-layout">
        <label class="settings-mobile-selector">
          <FormSelect v-model="selectedPanelId" :aria-label="t('themeSettings.panel')">
            <option v-for="panelId in panelIds" :key="panelId" :value="panelId">{{ themeLabel('panel', panelId) }}</option>
          </FormSelect>
        </label>
        <nav class="panel-list" :aria-label="t('themeSettings.panels')">
          <button
            v-for="panelId in panelIds"
            :key="panelId"
            type="button"
            class="panel-item"
            :class="{ active: selectedPanelId === panelId }"
            @click="selectedPanelId = panelId"
          >
            <span>{{ themeLabel('panel', panelId) }}</span>
            <small>{{ panelSummary(panelId) }}</small>
          </button>
        </nav>

        <div v-if="selectedPanel" class="panel-fields">
          <div class="form-head">
            <h3>{{ themeLabel('panel', selectedPanelId) }}</h3>
          </div>
          <div class="panel-groups">
            <section v-for="group in selectedGroups" :key="group.id" class="theme-group">
              <h4>{{ themeLabel('group', group.id) }}</h4>
              <div class="form-grid">
                <component v-for="[key, value] in group.entries" :key="`${group.id}.${key}`"
                  :is="isColorField(group.id, key, value) ? 'div' : 'label'" :class="{ 'color-field': isColorField(group.id, key, value) }">
                  <span>{{ fieldLabel(group.id, key) }}</span>
                  <template v-if="isColorField(group.id, key, value)">
                    <div class="color-row">
                      <input
                        class="color-picker"
                        type="color"
                        :aria-label="t('themeSettings.colorPicker', { field: fieldLabel(group.id, key) })"
                        :value="colorPickerHex(group.id, key)"
                        @input="setColorFromPicker(group.id, key, inputValue($event))"
                      />
                      <FormTextInput
                        class="color-text"
                        :aria-label="fieldLabel(group.id, key)"
                        :model-value="fieldText(group.id, key)"
                        @update:model-value="setPanelField(group.id, key, $event)"
                      />
                    </div>
                    <details class="color-tools" :open="!compact">
                      <summary>{{ t('themeSettings.paletteAndOpacity') }}</summary>
                      <div class="color-tool-content">
                        <div class="palette-row" role="group" :aria-label="t('themeSettings.colorPalette')">
                          <button
                            v-for="color in PALETTE_COLORS"
                            :key="`${group.id}.${key}.${color}`"
                            type="button"
                            class="palette-swatch"
                            :style="{ background: color }"
                            :title="color"
                            :aria-label="color"
                            @click="setPaletteColor(group.id, key, color)"
                          ></button>
                          <button
                            type="button"
                            class="palette-swatch transparent"
                            :title="t('themeSettings.transparent')"
                            :aria-label="t('themeSettings.transparent')"
                            @click="setTransparent(group.id, key)"
                          ></button>
                        </div>
                        <div class="opacity-row">
                          <input
                            type="range"
                            min="0"
                            max="100"
                            :aria-label="t('themeSettings.opacity', { field: fieldLabel(group.id, key) })"
                            :value="colorOpacity(group.id, key)"
                            @input="setColorOpacity(group.id, key, inputValue($event))"
                          />
                          <span>{{ colorOpacity(group.id, key) }}%</span>
                        </div>
                      </div>
                    </details>
                  </template>
                  <template v-else-if="selectOptionsFor(key).length">
                    <FormSelect :model-value="fieldText(group.id, key)" @change="setPanelField(group.id, key, $event)">
                      <option v-for="option in selectOptionsFor(key)" :key="option" :value="option">{{ t(`themeSettings.option.${option || 'unset'}`) }}</option>
                    </FormSelect>
                  </template>
                  <template v-else-if="key === 'image'">
                    <div class="asset-row">
                      <FormTextInput
                        :model-value="fieldText(group.id, key)"
                        :placeholder="t('themeSettings.imagePlaceholder')"
                        @update:model-value="setPanelField(group.id, key, $event)"
                      />
                      <ActionButton
                        compact
                        :disabled="assetUploadingKey !== ''"
                        @click="openImagePicker(group.id, key)"
                      >
                        {{ t(assetUploadingKey === `${group.id}.${key}` ? 'themeSettings.uploading' : 'themeSettings.browse') }}
                      </ActionButton>
                    </div>
                  </template>
                  <template v-else>
                    <FormTextInput
                      :model-value="fieldText(group.id, key)"
                      @update:model-value="setPanelField(group.id, key, $event)"
                    />
                  </template>
                </component>
              </div>
            </section>
          </div>
          <div v-if="assetUploadError !== null" class="asset-error" role="alert">{{ t('themeSettings.uploadFailed', { message: appErrorMessage(assetUploadError) }) }}</div>
        </div>
      </div>
    </section>
  </div>
</template>

<style scoped src="./themeSettingsForm.css"></style>

<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, defineAsyncComponent, onMounted, onBeforeUnmount, provide, ref } from 'vue'
import {
  applyRuntimeEventConfig,
  listProviders,
  listTools,
  type ProviderInfo,
} from '../api'
import { formatRuntimeApplyErrors } from '../runtimeEventsConfig'
import { changedAccountDiscoveryProviders, useAccountModelDiscovery } from './settings/useAccountModelDiscovery'
import {
  getSettingsSection,
  listThemePresets,
  loadThemePreset,
  listSettingsSections,
  saveThemePreset,
  updateSettingsSection,
  type ProviderLimitCopyRequest,
  type ProviderModelAdditionRequest,
  type SettingsDocument,
  type SettingsSectionInfo,
  type ThemePresetInfo,
} from '../settingsApi'
import {
  DEFAULT_SETTINGS_SECTIONS, groupSettingsSections,
  settingsSectionLabel, settingsWarningLabel, useSettingsSections, virtualSettingsSections, type FocusedSettingsSection,
} from './settings/settingsSections'
import { createSettingsPageNavigation, settingsNavigationKey, useCompactSettings } from './settings/settingsNavigation'
const SettingsMobileCatalog = defineAsyncComponent(() => import('./settings/SettingsMobileCatalog.vue'))
import ActionButton from './ActionButton.vue'
import SelectionButton from './SelectionButton.vue'
const CompanionSettingsForm = defineAsyncComponent(() => import('./settings/CompanionSettingsForm.vue'))
const AccessSettingsPanel = defineAsyncComponent(() => import('./settings/AccessSettingsPanel.vue'))
const ComputerUseSettingsForm = defineAsyncComponent(() => import('./settings/ComputerUseSettingsForm.vue'))
const DefaultSettingsForm = defineAsyncComponent(() => import('./settings/DefaultSettingsForm.vue'))
const ExpertModelSettings = defineAsyncComponent(() => import('./settings/ExpertModelSettings.vue'))
const ConversationContextSettingsGroup = defineAsyncComponent(() => import('./settings/ConversationContextSettingsGroup.vue'))
const LongTermMemorySettingsGroup = defineAsyncComponent(() => import('./settings/LongTermMemorySettingsGroup.vue'))
import { isMemorySettingsSection, mergeDefaults, projectDefaults } from './settings/memorySettingsDocument'
const McpServerSettingsForm = defineAsyncComponent(() => import('./settings/McpServerSettingsForm.vue'))
import { MCP_SETTINGS_SECTION, mcpSettingsContent, mergeMcpSettings } from './settings/mcpSettingsDocument'
const GroupSettingsForm = defineAsyncComponent(() => import('./settings/GroupSettingsForm.vue'))
const HarnessSettingsPanel = defineAsyncComponent(() => import('./settings/HarnessSettingsPanel.vue'))
const KnowledgeSettingsPanel = defineAsyncComponent(() => import('./settings/KnowledgeSettingsPanel.vue'))
const SkillsSettingsPanel = defineAsyncComponent(() => import('./settings/SkillsSettingsPanel.vue'))
const GatewaySettingsPanel = defineAsyncComponent(() => import('./settings/GatewaySettingsPanel.vue'))
const GatewayUsagePanel = defineAsyncComponent(() => import('./settings/GatewayUsagePanel.vue'))
const PeerNetworkPanel = defineAsyncComponent(() => import('./settings/PeerNetworkPanel.vue'))
const NodeSyncSettingsPanel = defineAsyncComponent(() => import('./settings/NodeSyncSettingsPanel.vue'))
const LocalModelSettingsPanel = defineAsyncComponent(() => import('./settings/LocalModelSettingsPanel.vue'))
const ModelProviderSettingsForm = defineAsyncComponent(() => import('./settings/ModelProviderSettingsForm.vue'))
const PressureSettingsPanel = defineAsyncComponent(() => import('./settings/PressureSettingsPanel.vue'))
const ProviderTestSettingsPanel = defineAsyncComponent(() => import('./settings/ProviderTestSettingsPanel.vue'))
const RuntimeEventsSettingsForm = defineAsyncComponent(() => import('./settings/RuntimeEventsSettingsForm.vue'))
const StaticSettingsPanel = defineAsyncComponent(() => import('./settings/StaticSettingsPanel.vue'))
const SystemExitPanel = defineAsyncComponent(() => import('./settings/SystemExitPanel.vue'))
const SoftwareUpdatePanel = defineAsyncComponent(() => import('./settings/SoftwareUpdatePanel.vue'))
const DisplayLanguageSetting = defineAsyncComponent(() => import('./settings/DisplayLanguageSetting.vue'))
const ThemeSettingsForm = defineAsyncComponent(() => import('./settings/ThemeSettingsForm.vue'))
const WorkspacePreferencesPanel = defineAsyncComponent(() => import('./settings/WorkspacePreferencesPanel.vue'))
const ToolSettingsForm = defineAsyncComponent(() => import('./settings/ToolSettingsForm.vue'))
const NodePresetEditor = defineAsyncComponent(() => import('./settings/NodePresetEditor.vue'))
import { applyWorkspaceTheme, DEFAULT_THEME_PRESET_ID } from '../theme'
import { t, useI18n } from '../i18n'
import { DESKTOP_SETTINGS_SHORTCUTS, directorySettingsSections, isDesktopSettingsShortcut } from '../workspaceDirectoryFeatures'

const props = withDefaults(defineProps<{
  backLabel?: string
  showBackButton?: boolean
  focusedSection?: FocusedSettingsSection
  excludeDesktopShortcuts?: boolean
  excludePeerNetwork?: boolean
  phoneSkin?: boolean
}>(), {
  backLabel: 'Back',
  showBackButton: true,
})

const compact = useCompactSettings()
const { locale } = useI18n()

const emit = defineEmits<{
  back: []
  openNode: [target: { graphId: string; nodeId: string }]
  providersUpdated: []
  toolsUpdated: [tools: string[]]
  defaultsUpdated: [value: Record<string, unknown>]
  deviceNameUpdated: [name: string]
}>()

const sections = ref<SettingsSectionInfo[]>(DEFAULT_SETTINGS_SECTIONS.slice())
const activeSection = ref<string>(props.focusedSection || (props.excludeDesktopShortcuts ? 'defaults' : 'model-provider'))
const loadedDocument = ref<SettingsDocument | null>(null)
const editorContent = ref('')
const advancedMode = ref(false)
const loading = ref(false)
const saving = ref(false)
const {
  limits: accountModelLimits,
  busyIds: modelDiscoveryBusyIds,
  errors: modelDiscoveryErrors,
  refresh: refreshAccountModels,
} = useAccountModelDiscovery(async (refreshedIds) => {
  emit('providersUpdated')
  await loadCatalogForForms()
  if (
    activeSection.value === 'model-provider'
    && !dirty.value
    && !saving.value
    && refreshedIds.some(id => !id.startsWith('official:'))
  ) {
    try {
      const latest = await getSettingsSection('model-provider')
      if (activeSection.value === 'model-provider' && !dirty.value && !saving.value) {
        loadedDocument.value = latest
        editorContent.value = loadedContent.value
      }
    } catch {
      // Ignore background reload failure; user can still reload manually.
    }
  }
})
const error = ref('')
const status = ref('')
const providers = ref<ProviderInfo[]>([])
const availableTools = ref<string[]>([])
const themePresets = ref<ThemePresetInfo[]>([])
const activeThemePresetId = ref(DEFAULT_THEME_PRESET_ID)
const expertModelEditor = ref<InstanceType<typeof ExpertModelSettings> | null>(null)
const expertModelDirty = computed(() => !!expertModelEditor.value?.dirty)
const expertModelRevision = ref(0)
const nodePresetDirty = ref(false)
const nodePresetBusy = ref(false)
const gatewayDirty = ref(false)
const gatewayBusy = ref(false)
const localModelDirty = ref(false)
const peerNetworkDirty = ref(false)
const peerNetworkBusy = ref(false)
const preferencesBusy = ref(false)
const pendingProviderLimitCopies = ref<ProviderLimitCopyRequest[]>([])
const pendingProviderModelAdditions = ref<ProviderModelAdditionRequest[]>([])
const providerLimitSourceIds = ref<Record<string, string>>({})
const modelProviderFormRevision = ref(0)
const backButtonLabel = computed(() => {
  if (props.backLabel === 'Back') return t('common.back')
  return props.backLabel
})

const availableSections = useSettingsSections(sections)
const displaySections = computed(() => availableSections.value.filter(section => section.id !== 'companion' && section.id !== 'theme'
  && !directorySettingsSections.has(section.id)
  && (!props.excludePeerNetwork || section.id !== 'peer-network')
  && (!props.excludeDesktopShortcuts || !isDesktopSettingsShortcut(section.id))))
const catalogSection = computed(() => {
  if (activeSection.value === 'companion') return 'defaults'
  if (activeSection.value === 'theme') return 'preferences'
  return activeSection.value
})
const withinDefaults = computed(() => !props.focusedSection && catalogSection.value === 'defaults')
const sectionGroups = computed(() => groupSettingsSections(displaySections.value))

const currentSection = computed(() => {
  return availableSections.value.find((item) => item.id === activeSection.value) || null
})

const activeLabel = computed(() => {
  if (props.focusedSection && isDesktopSettingsShortcut(props.focusedSection)) {
    return t(DESKTOP_SETTINGS_SHORTCUTS[props.focusedSection])
  }
  const section = currentSection.value
  return section ? settingsSectionLabel(section) : activeSection.value
})

const isProviderTest = computed(() => activeSection.value === 'provider-test')
const isAuthorization = computed(() => activeSection.value === 'authorization')
const isHarness = computed(() => activeSection.value === 'harness')
const isKnowledge = computed(() => activeSection.value === 'knowledge')
const isSkills = computed(() => activeSection.value === 'skills')
const isGateway = computed(() => activeSection.value === 'gateway')
const isPressure = computed(() => activeSection.value === 'pressure')
const isToolStats = computed(() => activeSection.value === 'tool-stats')
const isNodePresetEditor = computed(() => activeSection.value === 'node-preset-editor')
const isExitSection = computed(() => activeSection.value === 'exit')
const isPeerNetwork = computed(() => activeSection.value === 'peer-network')
const isNodeSync = computed(() => activeSection.value === 'node-sync')
const isLocalModel = computed(() => activeSection.value === 'local-model')
const isLanguage = computed(() => activeSection.value === 'language')
const isPreferences = computed(() => activeSection.value === 'preferences')
const isMcpSettings = computed(() => activeSection.value === MCP_SETTINGS_SECTION)
const usesDefaultsDocument = computed(() => activeSection.value === 'defaults' || isMemorySettingsSection(activeSection.value))
const isVirtualSection = computed(() => virtualSettingsSections.has(activeSection.value))
const loadedContent = computed(() => {
  const document = loadedDocument.value
  if (!document) return ''
  if (isMcpSettings.value) return mcpSettingsContent(document.data)
  if (usesDefaultsDocument.value) return `${JSON.stringify(projectDefaults(activeSection.value, document.data), null, 2)}\n`
  return document.content
})
const dirty = computed(() => (
  !isVirtualSection.value
  && (
    editorContent.value !== loadedContent.value
    || (
      activeSection.value === 'model-provider'
      && (pendingProviderLimitCopies.value.length > 0 || pendingProviderModelAdditions.value.length > 0)
    )
  )
))
const settingsBusy = computed(() => loading.value || saving.value || (isPeerNetwork.value && peerNetworkBusy.value)
  || (isPreferences.value && preferencesBusy.value)
  || (isNodePresetEditor.value && nodePresetBusy.value) || (isGateway.value && gatewayBusy.value))
const hasChanges = computed(() => dirty.value || localModelDirty.value || expertModelDirty.value || nodePresetDirty.value
  || gatewayDirty.value || (isPeerNetwork.value && peerNetworkDirty.value))
const validationWarnings = computed(() => {
  const profiles = loadedDocument.value?.profile_warnings ?? []
  const profileText = new Set(profiles.map(warning => `${warning.field}：${warning.zh}`))
  const other = (loadedDocument.value?.warnings ?? []).filter(warning => warning && !profileText.has(warning))
  const scope = activeSection.value === 'context-compaction' ? 'conversationContext.'
    : activeSection.value === 'long-term-memory' ? 'longTermMemory.' : ''
  return [...other, ...profiles.filter(warning => warning.field.startsWith(scope))
    .map(warning => locale.value === 'en-US' ? warning.en : warning.zh)]
})

const formData = computed<Record<string, unknown> | null>(() => {
  try {
    const parsed = JSON.parse(editorContent.value || '{}')
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed as Record<string, unknown> : null
  } catch {
    return null
  }
})

function replaceData(data: Record<string, unknown>) {
  editorContent.value = `${JSON.stringify(data, null, 2)}\n`
  status.value = ''
  error.value = ''
}

async function loadCatalog() {
  const [nextProviders, nextTools] = await Promise.all([
    listProviders(),
    listTools(),
  ])
  providers.value = nextProviders
  availableTools.value = nextTools
}

function memorySettingsData(key: 'conversationContext' | 'longTermMemory'): Record<string, unknown> {
  const data = formData.value?.[key]
  return data && typeof data === 'object' && !Array.isArray(data) ? data as Record<string, unknown> : {}
}

function syncThemePresetState(document: SettingsDocument | null) {
  if (!document || document.section !== 'theme') return
  activeThemePresetId.value = String(document.active_preset_id || activeThemePresetId.value || DEFAULT_THEME_PRESET_ID)
  themePresets.value = Array.isArray(document.presets) ? document.presets : themePresets.value
}

async function loadCatalogForForms() {
  try {
    await loadCatalog()
  } catch (e: any) {
    error.value = String(e?.message || e)
  }
}

async function loadSections() {
  const nextSections = await listSettingsSections()
  sections.value = nextSections.length ? nextSections : DEFAULT_SETTINGS_SECTIONS.slice()
  if (!displaySections.value.some((item) => item.id === catalogSection.value)) {
    activeSection.value = displaySections.value[0]?.id || 'defaults'
  }
}

async function loadSection(sectionId = activeSection.value) {
  if (virtualSettingsSections.has(sectionId) || sectionId === 'anim-editor') {
    activeSection.value = sectionId
    loadedDocument.value = null
    editorContent.value = ''
    advancedMode.value = false
    error.value = ''
    status.value = ''
    nodePresetDirty.value = false
    gatewayDirty.value = false
    return
  }
  loading.value = true
  error.value = ''
  status.value = ''
  try {
    const document = await getSettingsSection(sectionId === MCP_SETTINGS_SECTION || isMemorySettingsSection(sectionId) ? 'defaults' : sectionId)
    activeSection.value = sectionId
    nodePresetDirty.value = false
    gatewayDirty.value = false
    loadedDocument.value = document
    editorContent.value = loadedContent.value
    if (sectionId === 'defaults') expertModelRevision.value += 1
    if (sectionId === 'model-provider') {
      accountModelLimits.value = null
      modelDiscoveryErrors.value = {}
      pendingProviderLimitCopies.value = []
      pendingProviderModelAdditions.value = []
      providerLimitSourceIds.value = {}
      modelProviderFormRevision.value += 1
    }
    syncThemePresetState(document)
    advancedMode.value = false
  } catch (e: any) {
    error.value = String(e?.message || e)
  } finally {
    loading.value = false
  }
}

async function selectSection(sectionId: string) {
  if (settingsBusy.value) return
  if (sectionId === activeSection.value) { sectionOpen.value = true; return }
  if (!confirmLeave()) return
  sectionOpen.value = true
  await loadSection(sectionId)
}

const { sectionOpen, detailBack, confirmLeave, handleBack } = createSettingsPageNavigation({
  compact,
  busy: settingsBusy,
  hasChanges,
  confirmDiscard: () => window.confirm(t(nodePresetDirty.value ? 'settings.discardNodePreset' : 'settings.unsavedConfirm')),
  exit: () => emit('back'),
  sectionOnly: !!props.focusedSection,
})
provide(settingsNavigationKey, { compact, detailBack })

async function reloadSection() {
  if (confirmLeave()) await loadSection()
}

function beforeUnload(event: BeforeUnloadEvent) {
  if (!hasChanges.value) return
  event.preventDefault()
  event.returnValue = ''
}
onMounted(() => window.addEventListener('beforeunload', beforeUnload))
onBeforeUnmount(() => window.removeEventListener('beforeunload', beforeUnload))

function handleProviderDuplicated(sourceProviderId: string, targetProviderId: string) {
  const sourceId = providerLimitSourceIds.value[sourceProviderId] || sourceProviderId
  pendingProviderLimitCopies.value.push({
    source_provider_id: sourceId,
    target_provider_id: targetProviderId,
  })
  providerLimitSourceIds.value = {
    ...providerLimitSourceIds.value,
    [targetProviderId]: sourceId,
  }
}

function handleProviderIdChanged(previousProviderId: string, nextProviderId: string) {
  const sourceId = providerLimitSourceIds.value[previousProviderId] || previousProviderId
  pendingProviderLimitCopies.value = pendingProviderLimitCopies.value.map((copy) => (
    copy.target_provider_id === previousProviderId
      ? { ...copy, target_provider_id: nextProviderId }
      : copy
  ))
  pendingProviderModelAdditions.value = pendingProviderModelAdditions.value.map((addition) => (
    addition.provider_id === previousProviderId
      ? { ...addition, provider_id: nextProviderId }
      : addition
  ))
  const nextSourceIds = { ...providerLimitSourceIds.value }
  delete nextSourceIds[previousProviderId]
  nextSourceIds[nextProviderId] = sourceId
  providerLimitSourceIds.value = nextSourceIds
}

function handleProviderDeleted(providerId: string) {
  pendingProviderLimitCopies.value = pendingProviderLimitCopies.value.filter(
    (copy) => copy.target_provider_id !== providerId,
  )
  pendingProviderModelAdditions.value = pendingProviderModelAdditions.value.filter(
    (addition) => addition.provider_id !== providerId,
  )
  const nextSourceIds = { ...providerLimitSourceIds.value }
  delete nextSourceIds[providerId]
  providerLimitSourceIds.value = nextSourceIds
}

function handleProviderModelAdded(providerId: string, modelId: string) {
  if (pendingProviderModelAdditions.value.some(
    (addition) => addition.provider_id === providerId && addition.model_id === modelId,
  )) return
  pendingProviderModelAdditions.value.push({ provider_id: providerId, model_id: modelId })
}

function providerLimitCopiesForSave() {
  const dataProviders = formData.value?.providers
  if (!dataProviders || typeof dataProviders !== 'object' || Array.isArray(dataProviders)) return []
  return pendingProviderLimitCopies.value.filter(
    (copy) => Object.prototype.hasOwnProperty.call(dataProviders, copy.target_provider_id),
  )
}

function providerModelAdditionsForSave() {
  const dataProviders = formData.value?.providers
  if (!dataProviders || typeof dataProviders !== 'object' || Array.isArray(dataProviders)) return []
  return pendingProviderModelAdditions.value.filter(
    (addition) => Object.prototype.hasOwnProperty.call(dataProviders, addition.provider_id),
  )
}

function requestBack() {
  if (activeSection.value === 'theme' && props.focusedSection !== 'theme') {
    void selectSection('preferences')
    return
  }
  handleBack()
}

defineExpose({ requestBack, confirmLeave })

function formatJson() {
  error.value = ''
  status.value = ''
  try {
    const parsed = JSON.parse(editorContent.value)
    editorContent.value = `${JSON.stringify(parsed, null, 2)}\n`
  } catch (e: any) {
    error.value = String(e?.message || e)
  }
}

async function saveSection(expertOnly = false) {
  if (saving.value || (expertOnly && !expertModelDirty.value)) return
  saving.value = true
  error.value = ''
  status.value = ''
  try {
    if (expertModelEditor.value?.dirty) {
      await expertModelEditor.value.save()
      const { warnings, profile_warnings } = await getSettingsSection('defaults')
      if (loadedDocument.value) {
        loadedDocument.value = { ...loadedDocument.value, warnings, profile_warnings }
      }
      if (expertOnly || !dirty.value) {
        status.value = t('common.saved')
        return
      }
    }
    if (activeSection.value === 'events') {
      const parsed = JSON.parse(editorContent.value || '{}')
      const result = await applyRuntimeEventConfig(parsed)
      if (!result.ok) {
        throw new Error(formatRuntimeApplyErrors(result.errors))
      }
      editorContent.value = `${JSON.stringify(parsed, null, 2)}\n`
      loadedDocument.value = {
        section: 'events',
        label: 'Runtime Events',
        path: loadedDocument.value?.path || 'config/events.json',
        content: editorContent.value,
        data: parsed,
      }
      status.value = t('settings.applied')
      return
    }
    const sectionId = isMcpSettings.value || usesDefaultsDocument.value ? 'defaults' : activeSection.value
    let content = editorContent.value
    if (isMcpSettings.value && loadedDocument.value) {
      const current = await getSettingsSection(sectionId)
      content = mergeMcpSettings(content, loadedDocument.value.data, current.data)
    } else if (usesDefaultsDocument.value) {
      const edited = formData.value
      if (!edited) throw new Error(t('settings.invalidJson'))
      const current = await getSettingsSection(sectionId)
      content = JSON.stringify(mergeDefaults(activeSection.value, edited, current.data))
    }
    const previousData = loadedDocument.value?.data
    const document = await updateSettingsSection(
      sectionId,
      content,
      activeSection.value === 'model-provider' ? providerLimitCopiesForSave() : [],
      activeSection.value === 'model-provider' ? providerModelAdditionsForSave() : [],
    )
    loadedDocument.value = document
    editorContent.value = loadedContent.value
    if (activeSection.value === 'model-provider') {
      pendingProviderLimitCopies.value = []
      pendingProviderModelAdditions.value = []
      providerLimitSourceIds.value = {}
    }
    syncThemePresetState(document)
    status.value = document.restart_required && !isMcpSettings.value && !isMemorySettingsSection(activeSection.value) ? t('settings.restartRequired') : t('common.saved')
    if (activeSection.value === 'model-provider') {
      void refreshAccountModels(changedAccountDiscoveryProviders(previousData, document.data))
      emit('providersUpdated')
      await loadCatalogForForms()
    } else if (activeSection.value === 'toolsets') {
      await loadCatalog()
      emit('toolsUpdated', availableTools.value)
    } else if (activeSection.value === 'defaults') {
      emit('defaultsUpdated', document.data)
    } else if (activeSection.value === 'theme') {
      await applyWorkspaceTheme()
    }
  } catch (e: any) {
    error.value = String(e?.message || e)
  } finally {
    saving.value = false
  }
}

async function refreshThemePresets() {
  error.value = ''
  try {
    const catalog = await listThemePresets()
    activeThemePresetId.value = String(catalog.active_preset_id || DEFAULT_THEME_PRESET_ID)
    themePresets.value = Array.isArray(catalog.presets) ? catalog.presets : []
  } catch (errorDetails) {
    error.value = t('themeSettings.refreshFailed', { message: errorDetails instanceof Error ? errorDetails.message : String(errorDetails) })
  }
}

async function handleLoadThemePreset(presetId: string) {
  const safeId = String(presetId || '').trim()
  if (!safeId) return
  saving.value = true
  error.value = ''
  status.value = ''
  try {
    const document = await loadThemePreset(safeId)
    loadedDocument.value = document
    editorContent.value = document.content
    syncThemePresetState(document)
    await applyWorkspaceTheme()
    status.value = t('settings.loadedPreset', { preset: safeId })
  } catch (errorDetails) {
    error.value = t('themeSettings.loadFailed', { message: errorDetails instanceof Error ? errorDetails.message : String(errorDetails) })
  } finally {
    saving.value = false
  }
}

async function handleSaveThemePreset(presetId: string) {
  const safeId = String(presetId || '').trim()
  if (!safeId) {
    error.value = t('settings.themePresetRequired')
    return
  }
  saving.value = true
  error.value = ''
  status.value = ''
  try {
    const document = await saveThemePreset(safeId, editorContent.value)
    loadedDocument.value = document
    editorContent.value = document.content
    syncThemePresetState(document)
    await applyWorkspaceTheme()
    status.value = t('settings.savedPreset', { preset: safeId })
  } catch (errorDetails) {
    error.value = t('themeSettings.saveFailed', { message: errorDetails instanceof Error ? errorDetails.message : String(errorDetails) })
  } finally {
    saving.value = false
  }
}

onMounted(async () => {
  try {
    if (!props.focusedSection) await loadSections()
    await loadSection(activeSection.value)
    if (!props.focusedSection || isNodePresetEditor.value || activeSection.value === 'defaults' || activeSection.value === 'computer-use') await loadCatalogForForms()
  } catch (e: any) {
    error.value = String(e?.message || e)
  }
})
</script>

<template>
  <section class="settings-page" :class="{ 'settings-compact': compact, 'section-open': sectionOpen, 'focused-settings': focusedSection }">
    <header class="settings-head" data-dialog-drag>
      <div class="settings-title-wrap">
        <h1>{{ focusedSection || (compact && sectionOpen) ? activeLabel : t(excludeDesktopShortcuts ? 'personal.systemSettings' : 'common.settings') }}</h1>
        <div v-if="(focusedSection || (compact && sectionOpen)) && isNodePresetEditor && status" class="editor-state saved" role="status">{{ status }}</div>
        <div v-if="!focusedSection" class="settings-path">{{ loadedDocument?.path || currentSection?.path || (isAuthorization ? '.auth/access-control.json' : isGateway ? 'config/publicGateway.json · .auth/gateway/keys.json' : isProviderTest ? 'config/ProviderLimit.json' : isPressure ? '/api/providers/pressure' : isToolStats ? 'memories/*/runtime_events.jsonl · messages.jsonl · .cache/tool_stats' : isNodePresetEditor ? 'agent/*.json' : isExitSection ? 'AgentPark backend' : '') }}</div>
      </div>
      <div v-if="props.showBackButton || compact" class="settings-head-actions">
        <ActionButton compact :disabled="settingsBusy" @click="requestBack">
          ‹ {{ backButtonLabel }}
        </ActionButton>
      </div>
    </header>

    <div v-if="error && compact && !sectionOpen" class="settings-error" role="alert">{{ appErrorMessage(error) }}</div>
    <div class="settings-body">
      <SettingsMobileCatalog v-if="compact && !focusedSection" v-show="!sectionOpen" :sections="displaySections" :active="catalogSection" :disabled="settingsBusy" @select="selectSection" />
      <nav v-else-if="!focusedSection" class="settings-tabs" :aria-label="t('settings.sectionsAria')">
        <section v-for="group in sectionGroups" :key="group.key" class="settings-tab-group">
          <h2>{{ t(`settings.group.${group.key}`) }}</h2>
          <SelectionButton v-for="section in group.sections" :key="section.id" class="settings-tab"
            :active="catalogSection === section.id" :disabled="settingsBusy" @click="selectSection(section.id)">
            {{ settingsSectionLabel(section) }}
          </SelectionButton>
        </section>
      </nav>

      <main v-show="!compact || sectionOpen" class="settings-editor" :inert="loading || saving" :aria-busy="loading || saving">
        <nav v-if="withinDefaults" class="settings-default-tabs" :aria-label="t('settings.defaults')">
          <ActionButton v-for="id in ['defaults', 'companion']" :key="id" compact
            :variant="activeSection === id ? 'primary' : 'default'" :aria-pressed="activeSection === id"
            :disabled="settingsBusy" @click="selectSection(id)">{{ t(`settings.${id}`) }}</ActionButton>
        </nav>
        <div v-if="!isGateway && (!isVirtualSection || (!compact && !focusedSection))" class="editor-toolbar">
          <div class="editor-title">
            <span v-if="!focusedSection">{{ activeLabel }}</span>
            <span v-if="dirty || expertModelDirty" class="editor-state">{{ t('settings.unsaved') }}</span>
            <span v-else-if="status" class="editor-state saved">{{ status }}</span>
          </div>
          <div class="editor-actions">
            <ActionButton v-if="!isVirtualSection" compact :disabled="loading || saving" @click="reloadSection">{{ t('settings.reload') }}</ActionButton>
            <ActionButton v-if="!isVirtualSection" compact :disabled="loading || saving" @click="(!expertModelDirty || confirmLeave()) && (advancedMode = !advancedMode)">
              {{ advancedMode ? t('settings.form') : t('settings.advancedJson') }}
            </ActionButton>
            <ActionButton v-if="!isVirtualSection && advancedMode" compact :disabled="loading || saving" @click="formatJson">{{ t('settings.format') }}</ActionButton>
            <ActionButton v-if="!isVirtualSection" variant="primary" compact :disabled="loading || saving || (activeSection !== 'events' && !dirty && !expertModelDirty)" @click="saveSection()">
              {{ saving ? (activeSection === 'events' ? t('settings.applying') : t('common.saving')) : (activeSection === 'events' ? t('settings.apply') : t('common.save')) }}
            </ActionButton>
          </div>
        </div>

        <div :key="activeSection" class="settings-content" :class="{ 'settings-content--device': isPeerNetwork, 'settings-content--statistics': isToolStats }">
          <div v-if="validationWarnings.length" class="settings-warning" role="status">
            <strong>{{ t('settings.configurationWarning') }}</strong>
            <span v-for="warning in validationWarnings" :key="warning">{{ settingsWarningLabel(warning) }}</span>
          </div>

          <LocalModelSettingsPanel v-if="isLocalModel" @dirty="localModelDirty = $event" />
          <AccessSettingsPanel v-else-if="isAuthorization" />
          <HarnessSettingsPanel
            v-else-if="isHarness"
            @open-node="confirmLeave() && emit('openNode', $event)"
            @open-model-provider="selectSection('model-provider')"
          />
          <KnowledgeSettingsPanel v-else-if="isKnowledge" />
          <SkillsSettingsPanel v-else-if="isSkills" />
          <GatewaySettingsPanel v-else-if="isGateway" @dirty="gatewayDirty = $event" @busy="gatewayBusy = $event" />
          <GatewayUsagePanel v-else-if="activeSection === 'billing'" />
          <PeerNetworkPanel v-else-if="isPeerNetwork" :hide-heading="compact || !!focusedSection"
            @device-name-updated="$emit('deviceNameUpdated', $event)"
            @dirty="peerNetworkDirty = $event" @busy="peerNetworkBusy = $event">
            <slot name="device-network-actions" />
          </PeerNetworkPanel>
          <NodeSyncSettingsPanel v-else-if="isNodeSync" />
          <ProviderTestSettingsPanel v-else-if="isProviderTest" />
          <PressureSettingsPanel v-else-if="isPressure" />
          <StaticSettingsPanel v-else-if="isToolStats" />
          <NodePresetEditor
            v-else-if="isNodePresetEditor"
            :providers="providers"
            :available-tools="availableTools"
            @status="status = $event"
            @busy="nodePresetBusy = $event"
            @dirty="nodePresetDirty = $event"
          />
          <SoftwareUpdatePanel v-else-if="activeSection === 'software-update'" />
          <DisplayLanguageSetting v-else-if="isLanguage" />
          <WorkspacePreferencesPanel v-else-if="isPreferences" :phone-skin="phoneSkin"
            @edit-skin="selectSection('theme')" @busy="preferencesBusy = $event" />
          <SystemExitPanel v-else-if="isExitSection" />

          <textarea
            v-else-if="advancedMode"
            v-model="editorContent"
            class="json-editor"
            spellcheck="false"
            :disabled="loading || saving"
            :aria-label="`${activeLabel} JSON`"
          ></textarea>

          <template v-else>
            <ModelProviderSettingsForm
              v-if="activeSection === 'model-provider' && formData"
              :key="modelProviderFormRevision"
              :embedded-android="loadedDocument?.embedded_android === true"
              :saved-provider-ids="loadedDocument?.provider_ids"
              :saved-data="loadedDocument?.data"
              :discovery-limits="accountModelLimits"
              :discovery-busy-ids="modelDiscoveryBusyIds"
              :discovery-errors="modelDiscoveryErrors"
              :saving="saving"
              @refresh-models="refreshAccountModels([$event])"
              :data="formData"
              @update:data="replaceData"
              @provider-duplicated="handleProviderDuplicated"
              @provider-id-changed="handleProviderIdChanged"
              @provider-deleted="handleProviderDeleted"
              @provider-model-added="handleProviderModelAdded"
              @accounts-changed="loadCatalog(); emit('providersUpdated')"
              @open-node="confirmLeave() && emit('openNode', $event)"
            />
            <ToolSettingsForm
              v-else-if="activeSection === 'toolsets' && formData"
              :data="formData"
              :catalog="loadedDocument?.tool_catalog || []"
              :prompt-catalog="loadedDocument?.tool_prompt_catalog || []"
              @update:data="replaceData"
            />
            <ComputerUseSettingsForm v-else-if="activeSection === 'computer-use' && formData"
              :automatic="loadedDocument?.automatic_actor"
              :mcp-endpoint="loadedDocument?.mcp_endpoint"
              :complex-mcp-endpoint="loadedDocument?.complex_mcp_endpoint"
              :data="formData" :providers="providers" @update:data="replaceData" />
            <DefaultSettingsForm
              v-else-if="activeSection === 'defaults' && formData"
              :data="formData"
              :providers="providers" :available-tools="availableTools"
              :runtime="loadedDocument?.runtime"
              @update:data="replaceData"
            >
              <template #expert-models>
                <ExpertModelSettings :key="expertModelRevision" ref="expertModelEditor" :providers="providers" @save="saveSection(true)" />
              </template>
            </DefaultSettingsForm>
            <ConversationContextSettingsGroup
              v-else-if="activeSection === 'context-compaction' && formData"
              :data="memorySettingsData('conversationContext')"
              :defaults="loadedDocument?.conversation_context_defaults"
              @update:data="replaceData({ conversationContext: $event })"
            />
            <LongTermMemorySettingsGroup
              v-else-if="activeSection === 'long-term-memory' && formData"
              :data="memorySettingsData('longTermMemory')"
              :defaults="loadedDocument?.long_term_memory_defaults"
              @update:data="replaceData({ longTermMemory: $event })"
            />
            <McpServerSettingsForm v-else-if="isMcpSettings && formData" :data="formData" @update:data="replaceData" />
            <GroupSettingsForm
              v-else-if="activeSection === 'group' && formData && loadedDocument?.group_defaults"
              :data="formData"
              :defaults="loadedDocument.group_defaults"
              :disabled="loading || saving"
              @update:data="replaceData"
            />
            <CompanionSettingsForm
              v-else-if="activeSection === 'companion' && formData"
              :data="formData"
              @update:data="replaceData"
            />
            <RuntimeEventsSettingsForm
              v-else-if="activeSection === 'events' && formData"
              :data="formData"
              @update:data="replaceData"
            />
            <ThemeSettingsForm
              v-else-if="activeSection === 'theme' && formData"
              :data="formData"
              :presets="themePresets"
              :active-preset-id="activeThemePresetId"
              @update:data="replaceData"
              @load-preset="handleLoadThemePreset"
              @save-preset="handleSaveThemePreset"
              @refresh-presets="refreshThemePresets"
            />
            <div v-else-if="!error && !loading" class="settings-error">{{ t('settings.invalidJsonHelp') }}</div>
          </template>

          <div v-if="error" class="settings-error" role="alert">{{ appErrorMessage(error) }}</div>
        </div>
      </main>

      <div class="settings-loading" role="status">
        <span v-if="loading">{{ t('common.loading') }}</span>
      </div>
    </div>
  </section>
</template>

<style scoped src="./settings/SettingsPage.css"></style>
<style scoped src="./settings/SettingsMobile.css"></style>

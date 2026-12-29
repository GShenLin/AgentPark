<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import {
  listHarnessPlugins,
  operateHarnessPlugin,
  type CliPluginCatalog,
  type CliPluginItem,
  type HarnessPluginAction,
} from '../../harnessApi'
import { useCatalogRefresh } from '../../composables/useCatalogChanges'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

const PAGE_SIZE = 50

const props = defineProps<{
  harnessId: string
  disabled?: boolean
}>()

const expanded = ref(false)
const catalog = ref<CliPluginCatalog | null>(null)
const selectedProfile = ref('')
const filterTab = ref<'installed' | 'available' | 'all'>('installed')
const searchQuery = ref('')
const visibleLimit = ref(PAGE_SIZE)
const installSpec = ref('')
const loading = ref(false)
const actingKey = ref('')
const error = ref('')
const statusMessage = ref('')
const commandOutput = ref('')
let requestSeq = 0

function currentLocale() {
  return typeof document !== 'undefined' ? document.documentElement.lang || '' : ''
}

const installedPlugins = computed(() => (catalog.value?.plugins ?? []).filter(item => item.installed))
const availablePlugins = computed(() => (catalog.value?.plugins ?? []).filter(item => !item.installed))

const filteredPlugins = computed(() => {
  const all = catalog.value?.plugins ?? []
  const base = filterTab.value === 'installed'
    ? all.filter(item => item.installed)
    : filterTab.value === 'available'
      ? all.filter(item => !item.installed)
      : all
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) return base
  return base.filter(item =>
    item.name.toLowerCase().includes(q)
    || item.id.toLowerCase().includes(q)
    || item.description.toLowerCase().includes(q)
    || item.source.toLowerCase().includes(q)
    || item.category.toLowerCase().includes(q),
  )
})

const visiblePlugins = computed(() => filteredPlugins.value.slice(0, visibleLimit.value))
const remainingCount = computed(() => Math.max(0, filteredPlugins.value.length - visiblePlugins.value.length))
const busy = computed(() => Boolean(props.disabled) || loading.value || Boolean(actingKey.value))

async function load(profileOverride?: string) {
  const seq = ++requestSeq
  loading.value = true
  error.value = ''
  try {
    const next = await listHarnessPlugins(props.harnessId, {
      profile: profileOverride ?? selectedProfile.value,
      locale: currentLocale(),
    })
    if (seq !== requestSeq) return
    catalog.value = next
    if (next.capabilities.active_profile) {
      selectedProfile.value = next.capabilities.active_profile
    }
    const hasInstalled = next.plugins.some(item => item.installed)
    const hasAvailable = next.plugins.some(item => !item.installed)
    if (filterTab.value === 'installed' && !hasInstalled && hasAvailable) {
      filterTab.value = 'available'
    } else if (filterTab.value === 'available' && !hasAvailable) {
      filterTab.value = 'installed'
    }
    visibleLimit.value = PAGE_SIZE
  } catch (cause) {
    if (seq === requestSeq) {
      error.value = cause instanceof Error ? cause.message : String(cause)
    }
  } finally {
    if (seq === requestSeq) loading.value = false
  }
}

function toggleExpanded() {
  expanded.value = !expanded.value
  if (expanded.value && !catalog.value && !loading.value) {
    void load()
  }
}

function changeProfile(profile: string) {
  selectedProfile.value = profile
  statusMessage.value = ''
  commandOutput.value = ''
  void load(profile)
}

async function runOperation(action: HarnessPluginAction, target: string, key: string) {
  const cleaned = target.trim()
  if (!cleaned || busy.value) return
  actingKey.value = key
  error.value = ''
  statusMessage.value = ''
  commandOutput.value = ''
  try {
    const result = await operateHarnessPlugin(props.harnessId, {
      action,
      target: cleaned,
      profile: selectedProfile.value,
      locale: currentLocale(),
    })
    catalog.value = result.catalog
    if (result.catalog.capabilities.active_profile) {
      selectedProfile.value = result.catalog.capabilities.active_profile
    }
    commandOutput.value = result.output || ''
    statusMessage.value = result.restart_required
      ? t('harness.plugins.completedRestartHint')
      : t('harness.completed')
    if (action === 'install' && key === '__install__') {
      installSpec.value = ''
    }
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    actingKey.value = ''
  }
}

function pluginStatusLabel(plugin: CliPluginItem) {
  if (!plugin.installed) return t('harness.plugins.status.available')
  return plugin.enabled ? t('harness.plugins.status.enabled') : t('harness.plugins.status.disabled')
}

function pluginStatusClass(plugin: CliPluginItem) {
  if (!plugin.installed) return 'available'
  return plugin.enabled ? 'enabled' : 'disabled'
}

watch(() => props.harnessId, () => {
  requestSeq++
  expanded.value = false
  catalog.value = null
  selectedProfile.value = ''
  searchQuery.value = ''
  installSpec.value = ''
  error.value = ''
  statusMessage.value = ''
  commandOutput.value = ''
  actingKey.value = ''
  loading.value = false
})

watch([filterTab, searchQuery], () => {
  visibleLimit.value = PAGE_SIZE
})

useCatalogRefresh('plugins', () => {
  if (expanded.value && !actingKey.value) return load()
}, {
  matches: (event) => !event.harnessId || event.harnessId === props.harnessId,
})
</script>

<template>
  <section class="cli-plugins">
    <div class="cli-plugins-head">
      <button
        type="button"
        class="cli-plugins-toggle"
        :aria-expanded="expanded"
        @click="toggleExpanded"
      >
        <span class="cli-plugins-chevron">{{ expanded ? '▾' : '▸' }}</span>
        <span>{{ t('harness.plugins.title') }}</span>
        <span v-if="catalog" class="cli-plugins-count">
          {{ installedPlugins.length }} / {{ catalog.plugins.length }}
        </span>
      </button>
      <ActionButton v-if="expanded" compact :disabled="busy" @click="load()">
        {{ t('settings.reload') }}
      </ActionButton>
    </div>

    <div v-if="expanded" class="cli-plugins-body">
      <div v-if="catalog?.capabilities.profiles.length" class="cli-plugins-profile">
        <label>
          <span>{{ t('harness.plugins.profile') }}</span>
          <FormSelect
            :model-value="selectedProfile"
            :disabled="busy"
            @change="changeProfile($event)"
          >
            <option v-for="profile in catalog.capabilities.profiles" :key="profile" :value="profile">
              {{ profile }}
            </option>
          </FormSelect>
        </label>
      </div>

      <form
        v-if="catalog?.capabilities.can_install"
        class="cli-plugins-install"
        @submit.prevent="runOperation('install', installSpec, '__install__')"
      >
        <FormTextInput
          v-model="installSpec"
          :placeholder="catalog.capabilities.install_placeholder || t('harness.plugins.installPlaceholder')"
          :disabled="busy"
          autocomplete="off"
          spellcheck="false"
        />
        <ActionButton
          compact
          type="submit"
          variant="primary"
          :disabled="busy || !installSpec.trim()"
        >
          {{ actingKey === '__install__' ? t('harness.running') : t('harness.install') }}
        </ActionButton>
      </form>

      <div v-if="catalog && catalog.plugins.length > 0" class="cli-plugins-controls">
        <div class="cli-plugins-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            :aria-selected="filterTab === 'installed'"
            :class="['cli-plugins-tab', { active: filterTab === 'installed' }]"
            @click="filterTab = 'installed'"
          >
            {{ t('harness.plugins.tabInstalled') }} ({{ installedPlugins.length }})
          </button>
          <button
            v-if="availablePlugins.length > 0"
            type="button"
            role="tab"
            :aria-selected="filterTab === 'available'"
            :class="['cli-plugins-tab', { active: filterTab === 'available' }]"
            @click="filterTab = 'available'"
          >
            {{ t('harness.plugins.tabAvailable') }} ({{ availablePlugins.length }})
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="filterTab === 'all'"
            :class="['cli-plugins-tab', { active: filterTab === 'all' }]"
            @click="filterTab = 'all'"
          >
            {{ t('harness.plugins.tabAll') }} ({{ catalog.plugins.length }})
          </button>
        </div>
        <FormTextInput
          v-if="catalog.plugins.length > 6"
          v-model="searchQuery"
          class="cli-plugins-search"
          :placeholder="t('harness.plugins.searchPlaceholder')"
          autocomplete="off"
          spellcheck="false"
        />
      </div>

      <p v-if="loading && !catalog" class="cli-plugins-muted">{{ t('harness.plugins.loading') }}</p>
      <p v-if="error" role="alert" class="cli-plugins-error">{{ appErrorMessage(error) }}</p>
      <p v-for="warning in catalog?.warnings || []" :key="warning" role="status" class="cli-plugins-warn">
        {{ warning }}
      </p>
      <p v-if="statusMessage" role="status" class="cli-plugins-status">{{ statusMessage }}</p>
      <details v-if="commandOutput" class="cli-plugins-output">
        <summary>{{ t('harness.plugins.output') }}</summary>
        <pre>{{ commandOutput }}</pre>
      </details>

      <p v-if="catalog && !visiblePlugins.length && !loading" class="cli-plugins-muted">
        {{ searchQuery.trim() ? t('harness.plugins.noMatches') : t('harness.plugins.empty') }}
      </p>

      <ul v-if="visiblePlugins.length" class="cli-plugins-list">
        <li v-for="plugin in visiblePlugins" :key="plugin.id" class="cli-plugin-row">
          <div class="cli-plugin-info">
            <div class="cli-plugin-head">
              <strong class="cli-plugin-name">{{ plugin.name }}</strong>
              <span v-if="plugin.version" class="cli-plugin-meta">{{ plugin.version }}</span>
              <span v-if="plugin.source" class="cli-plugin-meta">{{ plugin.source }}</span>
              <span :class="['cli-plugin-badge', pluginStatusClass(plugin)]">{{ pluginStatusLabel(plugin) }}</span>
            </div>
            <div v-if="plugin.id !== plugin.name" class="cli-plugin-id">{{ plugin.id }}</div>
            <p v-if="plugin.description" class="cli-plugin-desc">{{ plugin.description }}</p>
            <p v-if="!plugin.supported_platform" class="cli-plugin-platform">
              {{ plugin.platform_note || t('harness.plugins.unsupportedPlatform') }}
            </p>
          </div>
          <div class="cli-plugin-actions">
            <ActionButton
              v-if="plugin.installed && plugin.toggleable"
              compact
              :disabled="busy || (!plugin.enabled && !plugin.supported_platform)"
              @click="runOperation(plugin.enabled ? 'disable' : 'enable', plugin.id, `${plugin.id}:toggle`)"
            >
              {{
                actingKey === `${plugin.id}:toggle`
                  ? t('harness.running')
                  : plugin.enabled
                    ? t('harness.plugins.disable')
                    : t('harness.plugins.enable')
              }}
            </ActionButton>
            <ActionButton
              v-if="plugin.installed && plugin.updatable"
              compact
              :disabled="busy"
              @click="runOperation('update', plugin.id, `${plugin.id}:update`)"
            >
              {{ actingKey === `${plugin.id}:update` ? t('harness.running') : t('harness.upgrade') }}
            </ActionButton>
            <ActionButton
              v-if="plugin.installed && plugin.removable"
              compact
              :disabled="busy"
              @click="runOperation('uninstall', plugin.id, `${plugin.id}:uninstall`)"
            >
              {{ actingKey === `${plugin.id}:uninstall` ? t('harness.running') : t('harness.uninstall') }}
            </ActionButton>
            <ActionButton
              v-if="!plugin.installed && plugin.installable"
              compact
              variant="primary"
              :disabled="busy || !plugin.supported_platform"
              @click="runOperation('install', plugin.install_spec || plugin.id, `${plugin.id}:install`)"
            >
              {{ actingKey === `${plugin.id}:install` ? t('harness.running') : t('harness.install') }}
            </ActionButton>
          </div>
        </li>
      </ul>

      <div v-if="remainingCount > 0" class="cli-plugins-more">
        <ActionButton compact @click="visibleLimit += PAGE_SIZE">
          {{ t('harness.plugins.showMore', { count: remainingCount }) }}
        </ActionButton>
      </div>
    </div>
  </section>
</template>

<style scoped src="./HarnessCliPlugins.css"></style>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { t } from '../i18n'
import { getSoftwareUpdateInfo } from '../softwareUpdateApi'

const props = defineProps<{ androidOnly?: boolean }>()
const androidVersion = /\bAgentParkAndroid\/([^\s]+)/.exec(navigator.userAgent)?.[1]
const androidUpdateAttribute = 'data-agentpark-android-update'
const androidUpdateStatusAttribute = 'data-agentpark-android-update-status'
const updateAvailable = ref(false)
const updateStatus = ref('')
let updateObserver: MutationObserver | undefined
const desktopVersion = ref<number | null>()
const error = ref('')
const label = computed(() => {
  if (androidVersion) return androidVersion
  if (error.value) return t('update.versionUnavailable')
  if (desktopVersion.value === undefined) return t('common.loading')
  return desktopVersion.value ?? t('update.sourceBuild')
})

onMounted(async () => {
  if (androidVersion) {
    const root = document.documentElement
    const syncUpdate = () => {
      updateAvailable.value = root.hasAttribute(androidUpdateAttribute)
      updateStatus.value = root.getAttribute(androidUpdateStatusAttribute) || ''
    }
    updateObserver = new MutationObserver(syncUpdate)
    updateObserver.observe(root, { attributes: true, attributeFilter: [androidUpdateAttribute, androidUpdateStatusAttribute] })
    syncUpdate()
    return
  }
  if (props.androidOnly) return
  try {
    desktopVersion.value = (await getSoftwareUpdateInfo()).version
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  }
})

onUnmounted(() => updateObserver?.disconnect())
</script>

<template>
  <component :is="androidVersion ? 'a' : 'div'" v-if="androidVersion || !androidOnly" class="current-version"
    :href="androidVersion ? '/__agentpark_android__/update' : undefined"
    :title="androidVersion ? t(updateAvailable ? 'mobile.appUpdateAvailable' : 'mobile.checkAppUpdate') : undefined">
    <span class="version-details">
      <span class="version-title">
        {{ t('update.version') }}
        <span v-if="updateAvailable" class="update-dot" role="img" :aria-label="t('mobile.appUpdateAvailable')" />
      </span>
      <small v-if="androidVersion && updateStatus" class="version-status" aria-live="polite">{{ updateStatus }}</small>
    </span>
    <span class="version-value" :title="error || undefined" aria-live="polite">{{ label }}</span>
  </component>
</template>

<style scoped>
.current-version { min-height: 48px; display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 8px 14px; }
a.current-version { color: var(--text-primary); }
a.current-version:hover { background: var(--bg-hover); }
a.current-version:focus-visible { outline-offset: -2px; }
.version-title { display: flex; align-items: center; gap: 6px; }
.version-details { display: grid; gap: 3px; min-width: 0; }
.version-status { color: var(--text-secondary); overflow-wrap: anywhere; }
.version-value { color: var(--text-secondary); text-align: end; overflow-wrap: anywhere; }
.update-dot { width: 7px; height: 7px; flex: none; border-radius: 50%; background: #e33a3f; }
</style>

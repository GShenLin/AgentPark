<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import { copyText } from '../clipboard'
import { t } from '../i18n'
import { peerApi } from '../peerNetworkApi'
import ActionButton from './ActionButton.vue'
import ConversationWindow from './ConversationWindow.vue'
import { peerPortalOrigin, portalSignInUrl } from '../portal/portalLocation'

defineProps<{ canManage: boolean }>()
const emit = defineEmits<{ openSettings: [] }>()
const pages = [
  { id: 'connect', label: 'phoneLink.remote' },
  { id: 'share', label: 'phoneLink.share' },
] as const
type Page = typeof pages[number]['id']
const open = ref(false)
const page = ref<Page>('connect')
const loading = ref(false)
const error = ref('')
const downloadUrl = ref('')
const copyStatus = ref('')
const image = ref('')
const title = computed(() => t(page.value === 'connect' ? 'personal.phoneLink' : 'phoneLink.share'))
let expiresTimer: ReturnType<typeof setTimeout> | undefined
let generation = 0

function show() {
  open.value = true
  void load('connect')
}

async function load(next: Page) {
  page.value = next
  const attempt = ++generation
  clearTimeout(expiresTimer)
  loading.value = true
  error.value = image.value = downloadUrl.value = copyStatus.value = ''
  try {
    const { default: qrCode } = await import('qrcode')
    if (attempt !== generation) return
    const startedAt = Date.now()
    const ticket = next === 'connect'
      ? await peerApi<{ server_ip: string; code: string; valid_for: number }>('/phone-sign-in', 'POST')
      : undefined
    const link = ticket
      ? portalSignInUrl(peerPortalOrigin(ticket.server_ip), ticket.code)
      : (await peerApi<{ url: string }>('/android-download')).url
    const qrImage = await qrCode.toDataURL(link, { width: 360, margin: 4 })
    if (attempt !== generation) return
    if (ticket) {
      const remainingMs = ticket.valid_for * 1000 - (Date.now() - startedAt)
      if (remainingMs <= 0) return
      expiresTimer = setTimeout(() => { image.value = '' }, remainingMs)
    } else {
      downloadUrl.value = link
    }
    image.value = qrImage
  } catch (cause) { if (attempt === generation) error.value = cause instanceof Error ? cause.message : String(cause) }
  finally { if (attempt === generation) loading.value = false }
}

async function copyDownload() {
  const attempt = generation
  try {
    await copyText(downloadUrl.value)
    if (attempt === generation) copyStatus.value = t('phoneLink.copied')
  } catch {
    if (attempt === generation) copyStatus.value = t('phoneLink.copyFailed')
  }
}

function close() {
  generation += 1
  clearTimeout(expiresTimer)
  open.value = loading.value = false
  image.value = downloadUrl.value = copyStatus.value = ''
}

function openSettings() {
  close()
  emit('openSettings')
}

onUnmounted(close)
</script>

<template>
  <button class="phone-link-trigger" type="button" :title="t('personal.phoneLink')"
    :aria-label="t('personal.phoneLink')" aria-haspopup="dialog" @click="show">
    <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true">
      <rect x="7" y="2.5" width="10" height="19" rx="2" /><path d="M10.5 18.5h3" />
    </svg>
  </button>
  <ConversationWindow v-if="open" size="compact-form" :label="title" @close="close">
    <header class="phone-link-heading">
      <h2>{{ title }}</h2>
      <ActionButton compact @click="close">{{ t('common.close') }}</ActionButton>
    </header>
    <div class="phone-link-body">
      <div class="phone-link-actions" role="group" :aria-label="t('personal.phoneLink')">
        <ActionButton v-for="item in pages" :key="item.id" compact :variant="page === item.id ? 'primary' : 'default'"
          :aria-pressed="page === item.id" @click="page !== item.id && load(item.id)">{{ t(item.label) }}</ActionButton>
      </div>
      <p v-if="loading" role="status">{{ t('common.loading') }}</p>
      <template v-else-if="error">
        <p role="alert">{{ error }}</p>
        <div class="phone-link-actions">
          <ActionButton compact @click="load(page)">{{ t('common.refresh') }}</ActionButton>
          <ActionButton v-if="page === 'connect' && canManage" compact @click="openSettings">{{ t('personal.deviceCenter') }}</ActionButton>
        </div>
      </template>
      <template v-else-if="page === 'connect'">
        <img v-if="image" :src="image" width="264" height="264" :alt="t('phoneLink.bindingCode')">
        <p>{{ t(image ? 'personal.phoneHelp' : 'portal.qrExpired') }}</p>
        <ActionButton compact @click="load('connect')">{{ t('portal.refreshQr') }}</ActionButton>
      </template>
      <template v-else>
        <img :src="image" width="264" height="264" :alt="t('phoneLink.downloadCode')">
        <p>{{ t('phoneLink.shareHelp') }}</p>
        <div class="phone-link-actions">
          <ActionButton compact @click="copyDownload">{{ t('phoneLink.copyDownload') }}</ActionButton>
          <a :href="downloadUrl" target="_blank" rel="noopener noreferrer">{{ t('phoneLink.download') }}</a>
        </div>
        <p v-if="copyStatus" role="status">{{ copyStatus }}</p>
      </template>
    </div>
  </ConversationWindow>
</template>

<style scoped>
.phone-link-trigger { display: grid; place-items: center; flex: none; width: 38px; height: 38px; padding: 0; color: var(--text-primary); background: transparent; border: 1px solid transparent; border-radius: 8px; cursor: pointer; }
.phone-link-trigger:hover { border-color: var(--border-subtle); background: var(--bg-hover); }
.phone-link-heading { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 12px 16px; border-bottom: 1px solid var(--border-subtle); }
h2 { margin: 0; font-size: 16px; }
.phone-link-body { display: grid; justify-items: center; gap: 12px; min-height: 0; overflow: auto; padding: 16px; }
.phone-link-actions { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 10px; }
.phone-link-body img { max-width: 100%; width: min(264px, 100%); height: auto; border-radius: 7px; }
.phone-link-body p { margin: 0; font-size: 13px; line-height: 1.6; text-align: center; }
.phone-link-body a { color: var(--text-accent); }
</style>

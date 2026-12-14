<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { nextTick, onMounted, onUnmounted, ref } from 'vue'
import robot from '../assets/workspace-robot.png?no-inline'
import ActionButton from '../components/ActionButton.vue'
import CurrentVersion from '../components/CurrentVersion.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import AndroidAppActions from '../mobile/AndroidAppActions.vue'
import { useAndroidPageBack } from '../mobile/androidBackNavigation'
import { t } from '../i18n'
import PortalSignIn from './PortalSignIn.vue'
import type { PortalQrMode } from './usePortalQrMode'
import { deviceDirectoryPath, isExplicitPhoneLogin, withPhoneLogin } from './portalLocation'

defineProps<{ busy: boolean; error: string; qrMode: PortalQrMode }>()
const emit = defineEmits<{ admin: [password: string]; qr: [code: string]; clearError: [] }>()
const android = /\bAgentParkAndroid\//.test(navigator.userAgent)
function currentForm() {
  return new URLSearchParams(globalThis.location?.search).get('auth')
}
const loginOpen = ref(['login', 'register', 'switch'].includes(currentForm() ?? ''))
const registering = ref(currentForm() === 'register')
const settingsOpen = ref(false)
const loginHeading = ref<HTMLHeadingElement>()
const welcomeHeading = ref<HTMLHeadingElement>()
const authHistoryKey = 'agentparkAuthChild'

async function setLoginOpen(open: boolean, register = false, navigate: 'push' | 'replace' | 'none' = 'push') {
  if (navigate !== 'none') {
    const url = new URL(location.href)
    if (open) url.searchParams.set('auth', register ? 'register' : 'login')
    else url.searchParams.delete('auth')
    const state = { ...history.state, [authHistoryKey]: navigate === 'push' && open }
    if (navigate === 'replace') history.replaceState(state, '', url)
    else history.pushState(state, '', url)
  }
  emit('clearError')
  registering.value = register
  loginOpen.value = open
  settingsOpen.value = false
  await nextTick()
  const heading = open ? loginHeading : welcomeHeading
  heading.value?.focus()
}
function restoreForm() {
  const form = currentForm()
  void setLoginOpen(form === 'login' || form === 'register' || form === 'switch', form === 'register', 'none')
}
function returnFromLogin() {
  if (currentForm() === 'switch') location.replace(withPhoneLogin(deviceDirectoryPath, isExplicitPhoneLogin(location.search)))
  else if (history.state?.[authHistoryKey] === true) history.back()
  else void setLoginOpen(false, false, 'replace')
}
useAndroidPageBack(() => {
  if (loginOpen.value) returnFromLogin()
  return true
})
onMounted(() => window.addEventListener('popstate', restoreForm))
onUnmounted(() => window.removeEventListener('popstate', restoreForm))
</script>

<template>
  <main class="portal-welcome" :class="{ 'showing-sign-in': loginOpen, 'phone-auth': loginOpen && qrMode === 'scan' }">
    <section v-if="!loginOpen" class="welcome-hero" aria-labelledby="welcome-title">
      <div class="welcome-art" aria-hidden="true"><img :src="robot" alt="" width="1167" height="1347" fetchpriority="high"></div>
      <div class="welcome-content">
        <div class="welcome-copy">
          <h1 id="welcome-title" ref="welcomeHeading" tabindex="-1">AgentPark</h1>
          <p class="welcome-title">{{ t('workspace.homeTitle') }}</p>
          <p class="welcome-tagline">{{ t('workspace.homeTagline') }}</p>
        </div>
        <div class="welcome-action">
          <ActionButton variant="primary" block :disabled="busy" @click="setLoginOpen(true)">{{ t(busy ? 'common.loading' : 'account.signIn') }}</ActionButton>
          <ActionButton block :disabled="busy" @click="setLoginOpen(true, true)">{{ t('pa.register') }}</ActionButton>
          <p v-if="error" class="welcome-error" role="alert">{{ appErrorMessage(error) }}</p>
        </div>
      </div>
    </section>
    <section v-else class="sign-in-card" aria-labelledby="sign-in-title">
      <header>
        <h1 id="sign-in-title" ref="loginHeading" tabindex="-1">{{ t(registering ? 'pa.register' : currentForm() === 'switch' ? 'personal.switchAccount' : 'account.signIn') }}</h1>
        <ActionButton compact :disabled="busy" @click="returnFromLogin">{{ t('common.back') }}</ActionButton>
      </header>
      <PortalSignIn :key="String(registering)" :register="registering" :start-with-password="currentForm() === 'switch'" :qr-mode="qrMode" @update:register="setLoginOpen(true, $event)" :busy="busy" :error="error" @admin="emit('admin', $event)"
        @qr="emit('qr', $event)" @clear-error="emit('clearError')" />
      <footer v-if="android">
        <ActionButton compact @click="settingsOpen = true">{{ t('personal.title') }}</ActionButton>
      </footer>
    </section>
    <MobileActionSheet v-if="android && loginOpen" v-model:open="settingsOpen" :title="t('personal.title')">
      <AndroidAppActions />
      <CurrentVersion android-only />
    </MobileActionSheet>
  </main>
</template>

<style scoped>
.portal-welcome {
  --welcome-line: color-mix(in srgb, var(--text-primary) 13%, transparent);
  --welcome-accent: color-mix(in srgb, var(--text-accent) 60%, #458cba);
  height: 100dvh; overflow: auto; color: var(--text-primary);
  background: var(--bg-primary);
}
.showing-sign-in {
  background: var(--bg-secondary);
  padding: max(12px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right)) max(16px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
}
.welcome-hero {
  box-sizing: border-box;
  display: grid;
  grid-template-rows: 1fr auto;
  gap: clamp(12px, 3dvh, 30px);
  min-height: 100%;
  overflow: hidden;
  padding: max(12px, env(safe-area-inset-top)) max(22px, env(safe-area-inset-right))
    max(24px, calc(env(safe-area-inset-bottom) + 12px)) max(22px, env(safe-area-inset-left));
  background: radial-gradient(ellipse at 50% 30%, #38aeda14, transparent 65%);
}
.welcome-art { position: relative; isolation: isolate; display: grid; place-items: center; min-width: 0; }
.welcome-art::before, .welcome-art::after { content: ''; position: absolute; z-index: -1; }
.welcome-art::before {
  inset: -8% -12%; background: radial-gradient(circle, color-mix(in srgb, var(--welcome-accent) 33%, transparent) 1px, transparent 1.5px) 0 0 / 16px 16px,
    radial-gradient(ellipse, #38aeda3b, transparent 66%); mask-image: radial-gradient(ellipse, #000 33%, transparent 73%);
}
.welcome-art::after { width: min(75%, 340px); aspect-ratio: 1; border: 1px solid var(--welcome-line); border-radius: 50%; }
.welcome-art img { width: min(100%, 560px); height: clamp(130px, 52dvh, 460px); object-fit: contain; filter: drop-shadow(0 12px 20px #17344529); }
.welcome-content { width: min(100%, 440px); margin-inline: auto; }
h1, p { margin: 0; }
h1:focus { outline: none; }
.welcome-copy h1 { font-size: clamp(41px, 12vw, 64px); line-height: 1; letter-spacing: -.055em; }
.welcome-title { margin-top: 12px; font-size: clamp(18px, 5vw, 24px); line-height: 1.25; font-weight: 650; text-wrap: balance; }
.welcome-tagline { margin-top: 10px; color: var(--text-secondary); font-size: 14px; line-height: 1.6; text-wrap: pretty; }
.welcome-action { display: grid; gap: 10px; margin-top: 28px; }
.welcome-action :deep(button) { min-height: 50px; font-size: 16px; font-weight: 650; border-radius: 14px; }
.welcome-action :deep(button:first-child) { box-shadow: 0 10px 24px -12px color-mix(in srgb, var(--accent-blue) 65%, transparent); }
.welcome-error { color: var(--ui-danger-text); font-size: 14px; overflow-wrap: anywhere; }
.sign-in-card {
  display: grid; gap: 16px; width: min(100%, 460px); margin-inline: auto;
  padding: clamp(18px, 5vw, 26px); border: 1px solid var(--welcome-line); border-radius: 24px; background: var(--bg-primary);
  --ui-button-font-size: var(--desktop-body-size);
  font-family: var(--desktop-ui-font); font-size: var(--desktop-body-size); line-height: var(--desktop-body-line-height);
}
.sign-in-card > header { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.sign-in-card > footer { justify-self: end; }
.sign-in-card h1 { font-size: var(--desktop-title-size); font-weight: var(--desktop-title-weight); }
.phone-auth {
  padding: 0;
  background: var(--bg-primary);
}
.phone-auth .sign-in-card {
  min-height: 100%;
  grid-template: 'heading settings' auto 'form form' 1fr / minmax(0, 1fr) auto;
  gap: 18px 8px;
  border: 0;
  border-radius: 0;
  padding: max(16px, env(safe-area-inset-top)) max(18px, env(safe-area-inset-right))
    max(16px, calc(env(safe-area-inset-bottom) + 10px)) max(18px, env(safe-area-inset-left));
}
.phone-auth .sign-in-card > header { grid-area: heading; min-width: 0; }
.phone-auth .sign-in-card > header h1 { font-size: var(--desktop-section-size); overflow-wrap: anywhere; }
.phone-auth .sign-in-card > :deep(.portal-sign-in) { grid-area: form; align-self: start; }
.phone-auth .sign-in-card > :deep(.is-scan) { align-self: stretch; }
.phone-auth .sign-in-card > footer { grid-area: settings; align-self: center; }
.phone-auth .sign-in-card > :is(header, footer) :deep(button) { min-height: 44px; }
</style>

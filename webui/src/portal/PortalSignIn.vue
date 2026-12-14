<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, ref } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import { t } from '../i18n'
import PasswordForm from './PasswordForm.vue'
import PersonalSignIn from './PersonalSignIn.vue'
import PortalCodeScanner from './PortalCodeScanner.vue'
import { portalSignInCode } from './portalLocation'
import type { PortalQrMode } from './usePortalQrMode'

const props = defineProps<{ busy: boolean; error: string; qrMode: PortalQrMode; startWithPassword?: boolean }>()
const emit = defineEmits<{ admin: [password: string]; qr: [code: string]; clearError: [] }>()
const registering = defineModel<boolean>('register', { default: false })
const role = ref<'user' | 'admin'>('user')
const credentials = [
  { id: 'password', login: 'pa.passwordLogin', register: 'pa.passwordRegister' },
  { id: 'phone', login: 'pa.phoneLogin', register: 'pa.phoneRegister' },
  { id: 'email', login: 'pa.emailLogin', register: 'pa.emailRegister' },
] as const
const method = ref<'qr' | typeof credentials[number]['id']>(registering.value || props.startWithPassword ? 'password' : 'qr')
const scanning = computed(() => role.value === 'user' && method.value === 'qr' && props.qrMode === 'scan')
const password = ref('')
const scanError = ref('')
const otherMethodsOpen = ref(false)

function clearError() {
  scanError.value = ''
  emit('clearError')
}

function switchForm(register: boolean) {
  registering.value = register
  otherMethodsOpen.value = false
  role.value = 'user'
  method.value = register ? 'password' : 'qr'
  clearError()
}

function selectRole(next: typeof role.value) {
  if (props.busy || role.value === next) return
  role.value = next
  otherMethodsOpen.value = false
  method.value = 'qr'
  password.value = ''
  clearError()
}

function select(next: typeof method.value) {
  if (props.busy || method.value === next) return
  method.value = next
  clearError()
}

function selectCredential(next: typeof credentials[number]['id']) {
  otherMethodsOpen.value = false
  select(next)
}

function scan(value: string) {
  const code = portalSignInCode(value, location.origin)
  if (code) emit('qr', code)
  else scanError.value = t('portal.wrongQr')
}

function submit() {
  if (props.busy || role.value !== 'admin' || !password.value) return
  emit('admin', password.value)
  password.value = ''
}
</script>

<template>
  <div class="portal-sign-in" :class="{ 'is-scan': scanning, 'phone-sign-in': qrMode === 'scan' }">
    <div v-if="!registering" class="roles" role="group" :aria-label="t('portal.loginRole')">
      <button type="button" :aria-pressed="role === 'user'" :disabled="busy" @click="selectRole('user')">{{ t('portal.userLogin') }}</button>
      <button type="button" :aria-pressed="role === 'admin'" :disabled="busy" @click="selectRole('admin')">{{ t('portal.adminLogin') }}</button>
    </div>
    <template v-if="role === 'user'">
      <h2 v-if="method === 'qr'" class="scan-title">{{ t(qrMode === 'scan' ? 'portal.connectComputer' : 'portal.qrLogin') }}</h2>
      <div v-if="registering" class="credential-methods" role="group" :aria-label="t('portal.loginMethods')">
        <button v-for="item in credentials" :key="item.id" type="button" :aria-pressed="method === item.id"
          :disabled="busy" @click="select(item.id)">{{ t(item.register) }}</button>
      </div>
      <PasswordForm v-if="method === 'password'" :key="String(registering)" :register="registering" />
      <PortalCodeScanner v-else-if="scanning" :busy="busy" :help="t('portal.phoneScanHelp')" @scan="scan" @clear-error="clearError" />
      <PersonalSignIn v-else-if="method === 'qr'" method="browser" />
      <PersonalSignIn v-else :key="method + registering" :method="method" :register="registering" />
      <div class="sign-in-links">
        <button v-if="!registering" type="button" class="text-action other-methods-link" aria-haspopup="dialog"
          :disabled="busy" @click="otherMethodsOpen = true">{{ t('portal.otherLoginMethods') }}</button>
        <button v-if="!registering && method !== 'qr'" type="button" class="text-action other-methods-link" :disabled="busy"
          @click="select('qr')">{{ t(qrMode === 'scan' ? 'portal.connectComputer' : 'portal.qrLogin') }}</button>
        <button type="button" class="text-action" :disabled="busy"
          @click="switchForm(!registering)">{{ t(registering ? 'pa.backToLogin' : 'pa.register') }}</button>
      </div>
      <MobileActionSheet v-if="!registering" v-model:open="otherMethodsOpen" :title="t('portal.otherLoginMethods')" :bottom="qrMode === 'scan'">
        <div v-if="otherMethodsOpen" class="other-methods-list" :class="{ 'phone-methods-list': qrMode === 'scan' }">
          <ActionButton v-for="item in credentials" :key="item.id" :variant="qrMode === 'scan' ? 'menu' : 'default'" block :disabled="busy"
            @click="selectCredential(item.id)">{{ t(item.login) }}</ActionButton>
        </div>
      </MobileActionSheet>
    </template>
    <form v-else @submit.prevent="submit">
      <label>{{ t('portal.adminPassword') }}<FormTextInput v-model="password" name="password" type="password" autocomplete="current-password" required :disabled="busy" /></label>
      <ActionButton variant="primary" type="submit" block :disabled="busy || !password">{{ t('account.signIn') }}</ActionButton>
    </form>
    <p v-if="busy" role="status">{{ t('portal.signingIn') }}</p>
    <p v-if="scanError || error" class="login-error" role="alert">{{ appErrorMessage(scanError || error) }}</p>
  </div>
</template>

<style scoped>
.portal-sign-in, form, label { display: grid; gap: 13px; }
.portal-sign-in {
  min-width: 0;
  --ui-button-font-size: var(--desktop-body-size);
  --form-control-font-size: var(--desktop-body-size);
  font-family: var(--desktop-ui-font);
  font-size: var(--desktop-body-size);
  line-height: var(--desktop-body-line-height);
}
.portal-sign-in.is-scan { display: flex; flex-direction: column; }
.is-scan > :deep(.code-scanner) { flex: 1; }
label { gap: 6px; }
.portal-sign-in :deep(.form-text-input) { min-height: 44px; }
.portal-sign-in :deep(.action-button) { min-height: 44px; }
.roles {
  display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 4px;
  padding: 4px; border-radius: 12px; background: var(--bg-secondary);
}
.roles button, .credential-methods button {
  min-height: 44px; min-width: 0; padding: 6px; border: 1px solid transparent;
  border-radius: 9px; background: transparent; color: var(--text-secondary); font: inherit;
  overflow-wrap: anywhere;
}
.roles button[aria-pressed='true'] {
  border-color: var(--border-light); background: var(--bg-primary); color: var(--text-primary);
  font-weight: var(--desktop-title-weight);
}
.scan-title { margin: 0; font-size: var(--desktop-section-size); font-weight: var(--desktop-title-weight); }
.credential-methods {
  display: flex; flex-wrap: wrap; gap: 4px 8px; padding-bottom: 6px; border-bottom: 1px solid var(--border-light);
}
.credential-methods button[aria-pressed='true'] { background: var(--bg-secondary); color: var(--text-primary); }
.portal-sign-in button:focus:not(:focus-visible) { outline: none; }
p { margin: 0; color: var(--text-secondary); overflow-wrap: anywhere; }
.sign-in-links { display: flex; flex-wrap: wrap; justify-content: center; gap: 4px 12px; }
.text-action {
  min-height: 44px; border: 0; background: transparent; color: var(--text-accent);
  padding: 6px; font: inherit;
}
.text-action:hover:not(:disabled) { color: var(--text-primary); box-shadow: none; transform: none; text-decoration: underline; }
.other-methods-link { color: var(--text-secondary); font-size: var(--desktop-caption-size); }
.login-error { color: var(--ui-danger-text); }
.phone-sign-in { gap: 18px; }
.phone-sign-in :deep(form) { display: grid; gap: 14px; min-width: 0; }
.phone-sign-in :deep(form label) { gap: 7px; min-width: 0; }
.phone-sign-in :deep(form input) { width: 100%; min-width: 0; min-height: 46px; }
.phone-sign-in :deep(form button[type='submit']) { min-height: 48px; width: 100%; }
.phone-sign-in .roles { gap: 8px; }
.phone-sign-in .credential-methods {
  display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 7px; padding: 0; border: 0;
}
.phone-sign-in .credential-methods button {
  min-height: 48px; border-color: var(--border-light); font-size: var(--desktop-caption-size); line-height: 1.35;
}
.phone-sign-in .credential-methods button[aria-pressed='true'] { font-weight: 650; }
.other-methods-list { display: grid; gap: 8px; }
.phone-methods-list { gap: 0; }
.phone-methods-list :deep(.action-button.menu.block) {
  justify-content: flex-start; min-height: 50px; border: 0; border-radius: 0;
  padding-inline: 12px; text-align: start; font-size: var(--desktop-body-size);
}
.phone-methods-list :deep(.action-button.menu.block + .action-button.menu.block) { border-top: 1px solid var(--border-light); }
</style>

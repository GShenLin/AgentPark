<script setup lang="ts">
import { t } from '../../i18n'
import { computed } from 'vue'
import { findNativeAccountForOAuthProvider } from '../../nativeAccountApi'
import type { CodexAuthStatus } from '../../settingsApi'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import ApiKeyAliasField from './ApiKeyAliasField.vue'
import ProviderOAuthAccountBinding from './ProviderOAuthAccountBinding.vue'
import ProviderOfficialAuthControl from './ProviderOfficialAuthControl.vue'

const props = defineProps<{
  embeddedAndroid?: boolean
  providerType: string
  providerAuthId: string
  authMode: string
  authAccountId: string
  oauthSupported: boolean
  baseUrl: string
  apiKey: string
  xApiKey: string
  speechAccessKeyId: string
  speechSecretAccessKey: string
  rtcAppId: string
  vertexProject?: string
  vertexLocation?: string
  googleCredentialsPath?: string
  showDoubaoSpeechAuth: boolean
  busy: boolean
  status: CodexAuthStatus | null
  error: string
  loginLink: { provider: string; url: string; manualCode: boolean } | null
}>()

const rtc = computed(() => {
  if (props.providerType !== 'doubao') return false
  try { return new URL(props.baseUrl).hostname === 'rtc.volcengineapi.com' }
  catch { return false }
})

const oauthEnabled = computed(() => ['codex', 'oauth'].includes(props.authMode))
const managedOAuthAccount = computed(() => (
  oauthEnabled.value ? findNativeAccountForOAuthProvider(props.providerAuthId) ?? null : null
))

const emit = defineEmits<{
  field: [key: string, value: string]
  login: []
  submitLoginCode: []
  status: [value: CodexAuthStatus]
  account: [accountId: string]
  'manage-accounts': [accountId: string]
}>()
</script>

<template>
  <label>
    <span>{{ t('settingsDetail.type') }}</span>
    <FormSelect :model-value="providerType" @change="emit('field', 'type', $event)">
      <option value="">{{ t('settingsDetail.unset') }}</option>
      <option value="alpha_matting">alpha_matting</option>
      <option value="agnes">agnes</option>
      <option value="openai">openai</option>
      <option value="claude">claude</option>
      <option value="deepseek">deepseek</option>
      <option value="doubao">doubao</option>
      <option value="gemini">gemini</option>
      <option value="grok">grok</option>
      <option value="kimi">kimi</option>
      <option value="zhipu">zhipu</option>
      <option value="hyper3d">hyper3d</option>
    </FormSelect>
  </label>
  <div v-if="!embeddedAndroid && providerAuthId && !['none', 'vertex_adc'].includes(authMode)" class="provider-accounts">
    <ProviderOAuthAccountBinding
      v-if="managedOAuthAccount"
      :target-label="managedOAuthAccount.label"
      :selected-account-id="authAccountId"
      :busy="busy"
      :status="status"
      :error="error"
      @account="emit('account', $event)"
      @manage="emit('manage-accounts', managedOAuthAccount.id)"
    />
    <ProviderOfficialAuthControl
      v-else
      :oauth-enabled="['codex', 'oauth'].includes(authMode)"
      :oauth-supported="oauthSupported"
      :provider-auth-id="providerAuthId"
      :selected-account-id="authAccountId"
      :busy="busy"
      :status="status"
      :error="error"
      :login-link="loginLink?.provider === providerAuthId ? loginLink : null"
      @login="emit('login')"
      @submit-login-code="emit('submitLoginCode')"
      @status="emit('status', $event)"
      @account="emit('account', $event)"
    />
  </div>
  <label v-if="providerType === 'gemini'">
    <span>{{ t('settingsDetail.geminiAuthMode') }}</span>
    <FormSelect
      :model-value="authMode === 'vertex_adc' ? 'vertex_adc' : 'api_key'"
      @change="emit('field', 'authMode', $event)"
    >
      <option value="api_key">{{ t('settingsDetail.geminiAuthApiKey') }}</option>
      <option v-if="!embeddedAndroid || authMode === 'vertex_adc'" value="vertex_adc">{{ t('settingsDetail.geminiAuthVertexAdc') }}</option>
    </FormSelect>
  </label>
  <label v-if="providerType === 'gemini' && authMode === 'vertex_adc'">
    <span>{{ t('settingsDetail.vertexProject') }}</span>
    <FormTextInput :model-value="vertexProject || ''" placeholder="my-gcp-project" @update:model-value="emit('field', 'vertexProject', $event)" />
  </label>
  <label v-if="providerType === 'gemini' && authMode === 'vertex_adc'">
    <span>{{ t('settingsDetail.vertexLocation') }}</span>
    <FormTextInput :model-value="vertexLocation || ''" placeholder="us-central1" @update:model-value="emit('field', 'vertexLocation', $event)" />
  </label>
  <label v-if="providerType === 'gemini' && authMode === 'vertex_adc'">
    <span>{{ t('settingsDetail.googleCredentialsPath') }}</span>
    <FormTextInput :model-value="googleCredentialsPath || ''" @update:model-value="emit('field', 'googleCredentialsPath', $event)" />
    <small>{{ t('settingsDetail.googleCredentialsHint') }}</small>
  </label>
  <label v-if="!['codex', 'oauth', 'chatgpt_plan'].includes(authMode)">
    <span>{{ t('settingsDetail.baseUrl') }}</span>
    <FormTextInput :model-value="baseUrl" @update:model-value="emit('field', 'baseUrl', $event)" />
    <small v-if="authMode === 'none'">{{ t('settingsDetail.loopbackOnly') }}</small>
    <small v-else-if="providerType === 'gemini' && authMode === 'vertex_adc'">{{ t('settingsDetail.vertexBaseUrlHint') }}</small>
  </label>
  <ApiKeyAliasField
    v-if="!['codex', 'oauth', 'chatgpt_plan', 'none', 'vertex_adc'].includes(authMode)"
    :model-value="apiKey"
    @update:model-value="emit('field', 'apiKey', $event)"
  />
  <label v-if="!['codex', 'oauth'].includes(authMode) && showDoubaoSpeechAuth">
    <span>{{ t('settingsDetail.speechApiKeyName') }}</span>
    <FormTextInput :model-value="xApiKey" @update:model-value="emit('field', 'xApiKey', $event)" />
    <small>{{ t('settingsDetail.speechApiKeyHint') }}</small>
  </label>
  <label v-if="!['codex', 'oauth'].includes(authMode) && (showDoubaoSpeechAuth || rtc)">
    <span>{{ t('settingsDetail.speechAccessKeyName') }}</span>
    <FormTextInput :model-value="speechAccessKeyId" @update:model-value="emit('field', 'speechAccessKeyId', $event)" />
    <small>{{ t('settingsDetail.speechAccessKeyHint') }}</small>
  </label>
  <label v-if="rtc">
    <span>AI 音视频应用 AppId</span>
    <FormTextInput :model-value="rtcAppId" @update:model-value="emit('field', 'rtcAppId', $event)" />
    <small>使用 AI 音视频互动应用；AppKey 由服务端通过已配置的 Access Key 查询，不发送到浏览器。</small>
  </label>
  <label v-if="!['codex', 'oauth'].includes(authMode) && (showDoubaoSpeechAuth || rtc)">
    <span>{{ t('settingsDetail.speechSecretKeyName') }}</span>
    <FormTextInput :model-value="speechSecretAccessKey" @update:model-value="emit('field', 'speechSecretAccessKey', $event)" />
    <small>{{ t('settingsDetail.speechSecretKeyHint') }}</small>
  </label>
</template>

<style scoped>
.provider-accounts {
  grid-column: 1 / -1;
  min-width: 0;
}
label {
  display: flex;
  flex-direction: column;
  gap: 5px;
  color: var(--settings-ink, var(--text-primary));
  font-size: 12px;
}

small {
  color: var(--settings-muted, var(--text-secondary));
}
</style>

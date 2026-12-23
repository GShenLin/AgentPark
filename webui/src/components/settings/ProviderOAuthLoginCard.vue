<script setup lang="ts">
import { ref, watch } from 'vue'
import { copyText } from '../../clipboard'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'

const props = defineProps<{
  loginLink: { url: string; manualCode: boolean }
  isCodexProvider?: boolean
}>()

const emit = defineEmits<{
  submitLoginCode: []
}>()

const loginUrlField = ref<InstanceType<typeof FormTextInput> | null>(null)
const loginCopyMessage = ref('')

watch(() => props.loginLink.url, () => { loginCopyMessage.value = '' })

async function copyLoginUrl() {
  const url = props.loginLink.url
  if (!url) return
  let message = t('provider.loginUrlCopied')
  try {
    await copyText(url)
  } catch {
    loginUrlField.value?.select()
    message = t('provider.loginUrlSelected')
  }
  if (props.loginLink.url === url) loginCopyMessage.value = message
}
</script>

<template>
  <div class="oauth-login-card">
    <strong>{{ t('settingsContent.official.oauthUrl') }}</strong>
    <FormTextInput
      ref="loginUrlField"
      class="oauth-login-url"
      :model-value="loginLink.url"
      :aria-label="t('settingsContent.official.oauthUrl')"
      readonly
      @focus="loginUrlField?.select()"
    />
    <ActionButton compact type="button" @click="copyLoginUrl">{{ t('settingsContent.official.copyUrl') }}</ActionButton>
    <a :href="loginLink.url" target="_blank" rel="noopener noreferrer">{{ t('settingsContent.official.openOAuth') }}</a>
    <ActionButton v-if="loginLink.manualCode" compact type="button" @click="emit('submitLoginCode')">
      {{ t('settingsContent.official.pasteCode') }}
    </ActionButton>
    <small v-if="isCodexProvider">{{ t('settingsContent.official.signInOnHost') }}</small>
    <small v-if="loginCopyMessage" role="status">{{ loginCopyMessage }}</small>
  </div>
</template>

<style scoped src="./providerCredentials.css"></style>

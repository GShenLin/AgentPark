<script setup lang="ts">
import { defineAsyncComponent, onMounted, ref } from 'vue'
import { t } from '../i18n'
import { prepareBoardWorker } from './prepareBoardWorker'
import { resumeBoardRequests } from './boardRequests'

const App = defineAsyncComponent(() => import('../App.vue'))
const ready = ref(false)
const error = ref('')

onMounted(async () => {
  try {
    // Mount only once the remote window owns a scoped request channel.
    await prepareBoardWorker(undefined, '/peer-board/')
    const registration = await navigator.serviceWorker.ready
    if (registration.scope !== location.origin + '/peer-board/' ||
        registration.active !== navigator.serviceWorker.controller) {
      throw new Error(t('settingsContent.peer.windowUnavailable'))
    }
    resumeBoardRequests()
    ready.value = true
  } catch (cause) {
    error.value = String(cause)
  }
})
</script>

<template>
  <App v-if="ready" />
  <p v-else-if="error" role="alert">{{ error }}</p>
  <p v-else role="status">{{ t('app.loadingWorkspace') }}</p>
</template>

<script setup lang="ts">
import MobileActionSheet from '../components/MobileActionSheet.vue'
import { t } from '../i18n'
import PortalDisconnectAction from './PortalDisconnectAction.vue'

defineProps<{ logout: () => Promise<void>; disabled?: boolean }>()
const open = defineModel<boolean>('open', { required: true })
</script>

<template>
  <MobileActionSheet v-model:open="open" :title="t('personal.deviceCenter')" bottom>
    <slot />
    <PortalDisconnectAction v-if="open" :logout="logout" :disabled="disabled" @disconnected="open = false" />
  </MobileActionSheet>
</template>

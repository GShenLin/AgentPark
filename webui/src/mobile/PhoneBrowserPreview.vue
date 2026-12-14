<script setup lang="ts">
import { computed, ref } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import FormSelect from '../components/FormSelect.vue'
import { t } from '../i18n'
import { PHONE_PREVIEW_FRAME_ATTRIBUTE, PHONE_PREVIEW_PARAM } from './phonePreviewLocation'

const deviceSizes = {
  compact: { width: 360, height: 800 },
  standard: { width: 390, height: 844 },
  large: { width: 430, height: 932 },
} as const
const device = ref<keyof typeof deviceSizes>('standard')
const frameStyle = computed(() => ({
  '--phone-width': `${deviceSizes[device.value].width}px`,
  '--phone-height': `${deviceSizes[device.value].height}px`,
}))
const frame = ref<HTMLIFrameElement | null>(null)
const target = new URL(window.location.href)
target.searchParams.delete(PHONE_PREVIEW_PARAM)
const workspaceUrl = target.href
const frameAttributes = { [PHONE_PREVIEW_FRAME_ATTRIBUTE]: '' }

function reloadWorkspace() {
  frame.value?.contentWindow?.location.reload()
}
</script>

<template>
  <main class="phone-preview">
    <header class="preview-toolbar">
      <h1>{{ t('mobilePreview.title') }}</h1>
      <FormSelect v-model="device" :aria-label="t('mobilePreview.viewport')" compact>
        <option v-for="(size, id) in deviceSizes" :key="id" :value="id">{{ size.width }} px</option>
      </FormSelect>
      <ActionButton compact @click="reloadWorkspace">{{ t('mobilePreview.reload') }}</ActionButton>
      <a :href="workspaceUrl">{{ t('mobilePreview.desktop') }}</a>
    </header>
    <div class="preview-stage">
      <iframe ref="frame" class="preview-screen" :style="frameStyle" :src="workspaceUrl"
        :title="t('mobilePreview.title')" v-bind="frameAttributes" />
    </div>
  </main>
</template>

<style scoped>
.phone-preview {
  display: flex; flex-direction: column; height: 100dvh; min-width: 0; color: var(--text-primary);
  background: var(--bg-tertiary);
}
.preview-toolbar {
  display: flex; flex-wrap: wrap; flex: none; align-items: center; gap: 8px 12px; padding: 10px 16px;
  background: var(--bg-primary); border-bottom: 1px solid var(--border-light);
}
h1 { flex: 1 0 auto; margin: 0; font-size: 16px; font-weight: 650; }
.preview-toolbar :deep(select) { width: auto; min-height: 32px; }
.preview-toolbar a { padding: 4px; font-size: 13px; }
.preview-stage {
  flex: 1; min-height: 0; display: flex; justify-content: center; padding: 12px; overflow: hidden;
}
.preview-screen {
  display: block; width: min(100%, var(--phone-width)); height: min(100%, var(--phone-height));
  margin-block: auto; background: var(--bg-primary); border: 0; border-radius: 14px;
  box-shadow: 0 0 0 1px var(--border-light), var(--ui-dialog-shadow);
}
@media (max-width: 500px) {
  .preview-stage { padding: 0; }
  .preview-screen { border-radius: 0; }
}
</style>

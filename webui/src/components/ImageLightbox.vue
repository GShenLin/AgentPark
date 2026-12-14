<script setup lang="ts">
import { computed, ref } from 'vue'
import DialogCloseButton from './DialogCloseButton.vue'
import ImagePreview from './ImagePreview.vue'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import { t } from '../i18n'

const props = defineProps<{
  open: boolean
  src: string
  alt?: string
  fileName?: string
}>()

const emit = defineEmits<{
  (event: 'close'): void
}>()

const panel = ref<HTMLElement | null>(null)
useDialogLifecycle(panel, computed(() => props.open && !!props.src), () => emit('close'))
</script>

<template>
  <Teleport to="body">
    <div v-if="open && src" class="image-lightbox-backdrop" @click.self="emit('close')">
      <section ref="panel" class="image-lightbox" role="dialog" aria-modal="true" :aria-label="t('image.preview')" tabindex="-1">
        <div class="image-lightbox-toolbar">
          <slot name="actions" />
          <DialogCloseButton :aria-label="t('image.close')" @click="emit('close')" />
        </div>
        <ImagePreview :key="src" :src="src" :alt="alt" :file-name="fileName" />
        <slot name="feedback" />
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.image-lightbox-backdrop {
  position: fixed;
  inset: 0;
  z-index: 10000;
  display: grid;
  grid-template: minmax(0, 1fr) / minmax(0, 1fr);
  place-items: center;
  padding: max(24px, calc(env(titlebar-area-height, 0px) + 16px)) clamp(16px, 5vw, 64px) 24px;
  background: rgba(2, 6, 23, 0.72);
  backdrop-filter: blur(4px);
}

.image-lightbox {
  box-sizing: border-box;
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  width: min(1100px, 100%);
  height: min(760px, 100%);
  gap: 12px;
  padding: 12px;
  border: 1px solid var(--ui-dialog-border);
  border-radius: 16px;
  color: var(--ui-dialog-text, var(--text-primary));
  background: var(--ui-dialog-background, var(--bg-primary));
  box-shadow: var(--ui-dialog-shadow);
}

.image-lightbox-toolbar { display: flex; align-items: center; justify-content: end; gap: 12px; }

</style>

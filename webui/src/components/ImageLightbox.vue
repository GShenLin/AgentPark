<script setup lang="ts">
import { computed, ref } from 'vue'
import DialogCloseButton from './DialogCloseButton.vue'
import ImagePreview from './ImagePreview.vue'
import ImageViewerControls from './ImageViewerControls.vue'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import { useElementFullscreen } from '../composables/useElementFullscreen'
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
const preview = ref<InstanceType<typeof ImagePreview> | null>(null)
const active = computed(() => props.open && !!props.src)

const { fullscreen, nativeFullscreen, exit: exitFullscreen, toggle: toggleFullscreen } = useElementFullscreen(panel, {
  active,
})

const zoomPercent = computed(() => Math.round((preview.value?.scale ?? 1) * 100))
const canZoomIn = computed(() => preview.value?.canZoomIn ?? false)
const canZoomOut = computed(() => preview.value?.canZoomOut ?? false)

function closeLightbox() {
  if (fullscreen.value || nativeFullscreen.value) {
    void exitFullscreen()
  }
  emit('close')
}

function handleBackdropMouseDown() {
  if (fullscreen.value) return
  closeLightbox()
}

useDialogLifecycle(panel, active, () => {
  if (fullscreen.value) {
    void exitFullscreen()
    return
  }
  closeLightbox()
})
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open && src"
      class="image-lightbox-backdrop"
      :class="{ 'is-fullscreen': fullscreen }"
      @mousedown.self="handleBackdropMouseDown"
    >
      <section
        ref="panel"
        class="image-lightbox"
        :class="{ 'is-fullscreen': fullscreen }"
        role="dialog"
        aria-modal="true"
        :aria-label="t('image.preview')"
        tabindex="-1"
      >
        <div class="image-lightbox-toolbar">
          <slot name="actions" />
          <ImageViewerControls
            :zoom-percent="zoomPercent"
            :can-zoom-in="canZoomIn"
            :can-zoom-out="canZoomOut"
            :fullscreen="fullscreen"
            @zoom-in="preview?.zoomIn()"
            @zoom-out="preview?.zoomOut()"
            @reset-zoom="preview?.resetZoom()"
            @toggle-fullscreen="toggleFullscreen"
          />
          <DialogCloseButton :aria-label="t('image.close')" @click="closeLightbox" />
        </div>
        <ImagePreview
          ref="preview"
          :key="src"
          :src="src"
          :alt="alt"
          :file-name="fileName"
          external-fullscreen
          :fullscreen="fullscreen"
          :native-fullscreen="nativeFullscreen"
          @toggle-fullscreen="toggleFullscreen"
        />
        <div v-if="$slots.feedback" class="image-lightbox-feedback">
          <slot name="feedback" />
        </div>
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

.image-lightbox-backdrop.is-fullscreen {
  padding: 0;
}

.image-lightbox {
  position: relative;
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
  outline: none;
}

.image-lightbox.is-fullscreen,
.image-lightbox:fullscreen {
  grid-template-rows: minmax(0, 1fr);
  width: 100%;
  height: 100%;
  max-width: none;
  max-height: none;
  gap: 0;
  padding: 0;
  border: 0;
  border-radius: 0;
  box-shadow: none;
}

.image-lightbox-toolbar {
  display: flex;
  align-items: center;
  justify-content: end;
  gap: 8px;
}

.image-lightbox.is-fullscreen .image-lightbox-toolbar,
.image-lightbox:fullscreen .image-lightbox-toolbar {
  position: absolute;
  top: max(12px, env(safe-area-inset-top, 0px));
  right: max(12px, env(safe-area-inset-right, 0px));
  z-index: 4;
  padding: 6px;
  border: 1px solid var(--ui-dialog-border);
  border-radius: 12px;
  background: color-mix(in srgb, var(--ui-dialog-background, var(--bg-primary)) 88%, transparent);
  backdrop-filter: blur(8px);
  box-shadow: var(--shadow-md, 0 6px 20px rgba(0, 0, 0, 0.22));
}

.image-lightbox-feedback {
  position: absolute;
  left: 50%;
  bottom: 16px;
  z-index: 4;
  max-width: min(460px, calc(100% - 32px));
  transform: translateX(-50%);
  pointer-events: none;
}

.image-lightbox-feedback:empty {
  display: none;
}
</style>

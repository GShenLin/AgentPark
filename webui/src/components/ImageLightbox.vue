<script setup lang="ts">
import { computed, ref } from 'vue'
import DialogCloseButton from './DialogCloseButton.vue'
import ImagePreview from './ImagePreview.vue'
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
          <div class="image-lightbox-controls">
            <button
              type="button"
              class="image-lightbox-tool"
              :aria-label="t('image.zoomOut')"
              :title="t('image.zoomOut')"
              :disabled="!canZoomOut"
              @click="preview?.zoomOut()"
            >
              <svg viewBox="0 0 16 16" aria-hidden="true">
                <path d="M3.5 8h9" />
              </svg>
            </button>
            <button
              type="button"
              class="image-lightbox-tool image-lightbox-zoom-readout"
              :aria-label="t('image.zoomReset')"
              :title="t('image.zoomReset')"
              :disabled="!canZoomOut"
              @click="preview?.resetZoom()"
            >
              {{ zoomPercent }}%
            </button>
            <button
              type="button"
              class="image-lightbox-tool"
              :aria-label="t('image.zoomIn')"
              :title="t('image.zoomIn')"
              :disabled="!canZoomIn"
              @click="preview?.zoomIn()"
            >
              <svg viewBox="0 0 16 16" aria-hidden="true">
                <path d="M8 3.5v9M3.5 8h9" />
              </svg>
            </button>
            <button
              type="button"
              class="image-lightbox-tool"
              :aria-label="fullscreen ? t('image.exitFullscreen') : t('image.enterFullscreen')"
              :title="fullscreen ? t('image.exitFullscreen') : t('image.enterFullscreen')"
              :aria-pressed="fullscreen"
              @click="toggleFullscreen"
            >
              <svg v-if="fullscreen" viewBox="0 0 16 16" aria-hidden="true">
                <path d="M6 2.5V6H2.5M10 2.5V6h3.5M6 13.5V10H2.5M10 13.5V10h3.5" />
              </svg>
              <svg v-else viewBox="0 0 16 16" aria-hidden="true">
                <path d="M2.5 6V2.5H6M13.5 6V2.5H10M2.5 10v3.5H6M13.5 10v3.5H10" />
              </svg>
            </button>
          </div>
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

.image-lightbox-controls {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.image-lightbox-tool {
  display: inline-grid;
  flex: 0 0 auto;
  place-items: center;
  min-width: 30px;
  height: 30px;
  padding: 0 6px;
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  background: var(--bg-secondary);
  color: var(--text-secondary);
  font: inherit;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
  transition: border-color 120ms ease, background 120ms ease, color 120ms ease, transform 120ms ease;
}

.image-lightbox-tool:hover:not(:disabled) {
  border-color: var(--border-light);
  background: var(--bg-hover);
  color: var(--text-primary);
}

.image-lightbox-tool:active:not(:disabled) {
  transform: scale(0.94);
}

.image-lightbox-tool:focus-visible {
  outline: 2px solid var(--ui-control-focus, var(--accent-blue));
  outline-offset: 2px;
}

.image-lightbox-tool:disabled {
  cursor: default;
  opacity: 0.45;
}

.image-lightbox-tool svg {
  display: block;
  width: 14px;
  height: 14px;
  fill: none;
  stroke: currentColor;
  stroke-linecap: round;
  stroke-linejoin: round;
  stroke-width: 1.8;
}

.image-lightbox-zoom-readout {
  min-width: 48px;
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

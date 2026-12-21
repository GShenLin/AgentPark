<script setup lang="ts">
import { t } from '../i18n'

withDefaults(defineProps<{
  zoomPercent: number
  canZoomIn: boolean
  canZoomOut: boolean
  fullscreen: boolean
  showEnterFullscreen?: boolean
}>(), {
  showEnterFullscreen: true,
})

const emit = defineEmits<{
  zoomIn: []
  zoomOut: []
  resetZoom: []
  toggleFullscreen: []
}>()
</script>

<template>
  <div class="image-viewer-controls">
    <button
      type="button"
      class="image-viewer-tool"
      :aria-label="t('image.zoomOut')"
      :title="t('image.zoomOut')"
      :disabled="!canZoomOut"
      @click="emit('zoomOut')"
    >
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8h9" /></svg>
    </button>
    <button
      type="button"
      class="image-viewer-tool image-viewer-zoom-readout"
      :aria-label="t('image.zoomReset')"
      :title="t('image.zoomReset')"
      :disabled="!canZoomOut"
      @click="emit('resetZoom')"
    >
      {{ zoomPercent }}%
    </button>
    <button
      type="button"
      class="image-viewer-tool"
      :aria-label="t('image.zoomIn')"
      :title="t('image.zoomIn')"
      :disabled="!canZoomIn"
      @click="emit('zoomIn')"
    >
      <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3.5v9M3.5 8h9" /></svg>
    </button>
    <button
      v-if="showEnterFullscreen || fullscreen"
      type="button"
      class="image-viewer-tool"
      :aria-label="fullscreen ? t('image.exitFullscreen') : t('image.enterFullscreen')"
      :title="fullscreen ? t('image.exitFullscreen') : t('image.enterFullscreen')"
      :aria-pressed="fullscreen"
      @click="emit('toggleFullscreen')"
    >
      <svg v-if="fullscreen" viewBox="0 0 16 16" aria-hidden="true">
        <path d="M6 2.5V6H2.5M10 2.5V6h3.5M6 13.5V10H2.5M10 13.5V10h3.5" />
      </svg>
      <svg v-else viewBox="0 0 16 16" aria-hidden="true">
        <path d="M2.5 6V2.5H6M13.5 6V2.5H10M2.5 10v3.5H6M13.5 10v3.5H10" />
      </svg>
    </button>
  </div>
</template>

<style scoped>
.image-viewer-controls {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.image-viewer-tool {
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

.image-viewer-tool:hover:not(:disabled) {
  border-color: var(--border-light);
  background: var(--bg-hover);
  color: var(--text-primary);
}

.image-viewer-tool:active:not(:disabled) {
  transform: scale(0.94);
}

.image-viewer-tool:focus-visible {
  outline: 2px solid var(--ui-control-focus, var(--accent-blue));
  outline-offset: 2px;
}

.image-viewer-tool:disabled {
  cursor: default;
  opacity: 0.45;
}

.image-viewer-tool svg {
  display: block;
  width: 14px;
  height: 14px;
  fill: none;
  stroke: currentColor;
  stroke-linecap: round;
  stroke-linejoin: round;
  stroke-width: 1.8;
}

.image-viewer-zoom-readout {
  min-width: 48px;
}
</style>

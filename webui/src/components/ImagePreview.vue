<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { t } from '../i18n'
import { copyPreviewImage, savePreviewImage } from '../imagePreviewActions'
import { useElementFullscreen } from '../composables/useElementFullscreen'
import { useImageViewport } from '../composables/useImageViewport'
import ActionButton from './ActionButton.vue'

const NOTICE_AUTO_DISMISS_MS = 2500

const props = withDefaults(defineProps<{
  src: string
  alt?: string
  fileName?: string
  externalFullscreen?: boolean
  fullscreen?: boolean
  nativeFullscreen?: boolean
}>(), {
  externalFullscreen: false,
  fullscreen: false,
  nativeFullscreen: false,
})

const emit = defineEmits<{
  error: []
  toggleFullscreen: []
}>()

const root = ref<HTMLElement | null>(null)
const stage = ref<HTMLElement | null>(null)
const image = ref<HTMLImageElement | null>(null)
const menu = ref<HTMLElement | null>(null)

const loaded = ref(false)
const menuPoint = ref<{ x: number; y: number }>()
const busy = ref(false)
const error = ref('')
const notice = ref('')

let operation: AbortController | undefined
let noticeTimer: number | undefined

const isControlledFullscreen = computed(() => props.externalFullscreen)
const standaloneFullscreen = useElementFullscreen(root, { handleEscape: !props.externalFullscreen })
const isFullscreen = computed(() =>
  isControlledFullscreen.value ? !!props.fullscreen : standaloneFullscreen.fullscreen.value,
)
const isNativeFullscreen = computed(() => {
  if (isControlledFullscreen.value && props.nativeFullscreen) return true
  if (!isControlledFullscreen.value && standaloneFullscreen.nativeFullscreen.value) return true
  return (
    typeof document !== 'undefined' &&
    !!document.fullscreenElement &&
    !!root.value &&
    document.fullscreenElement.contains(root.value)
  )
})

const {
  scale,
  dragging,
  animating,
  canPan,
  canZoomIn,
  canZoomOut,
  zoomPercent,
  imageStyle,
  measureViewport,
  resetTransform,
  zoomIn,
  zoomOut,
  resetZoom,
  handleWheel,
  handlePointerDown,
  consumeMovedFlag,
} = useImageViewport({
  stage,
  image,
  loaded,
  onInteractionStart: () => {
    menuPoint.value = undefined
  },
})

function clearNoticeTimer() {
  if (noticeTimer !== undefined) {
    window.clearTimeout(noticeTimer)
    noticeTimer = undefined
  }
}

function showNotice(message: string) {
  clearNoticeTimer()
  notice.value = message
  noticeTimer = window.setTimeout(() => {
    notice.value = ''
    noticeTimer = undefined
  }, NOTICE_AUTO_DISMISS_MS)
}

function reset() {
  operation?.abort()
  clearNoticeTimer()
  resetTransform(false)
  loaded.value = false
  menuPoint.value = undefined
  busy.value = false
  error.value = ''
  notice.value = ''
}

watch(() => props.src, reset)
watch(isFullscreen, async () => {
  resetTransform(false)
  await nextTick()
  measureViewport()
})

function onImageLoad() {
  loaded.value = true
  error.value = ''
  measureViewport()
}

function imageFailed() {
  loaded.value = false
  resetTransform(false)
  error.value = t('image.loadFailed')
  emit('error')
}

function handleDoubleClick() {
  if (consumeMovedFlag()) return
  menuPoint.value = undefined
  if (isControlledFullscreen.value) {
    emit('toggleFullscreen')
  } else {
    standaloneFullscreen.toggle()
  }
}

async function openMenu(event: MouseEvent) {
  clearNoticeTimer()
  error.value = ''
  notice.value = ''
  menuPoint.value = { x: event.clientX, y: event.clientY }
  await nextTick()
  const element = menu.value
  if (!element || !menuPoint.value) return
  menuPoint.value = {
    x: Math.max(8, Math.min(event.clientX, window.innerWidth - element.offsetWidth - 8)),
    y: Math.max(8, Math.min(event.clientY, window.innerHeight - element.offsetHeight - 8)),
  }
  element.querySelector<HTMLButtonElement>('button:not(:disabled)')?.focus()
}

function dismissMenu(event: PointerEvent) {
  if (menuPoint.value && !menu.value?.contains(event.target as Node)) menuPoint.value = undefined
}

function keydown(event: KeyboardEvent) {
  if (event.isComposing) return
  if (menuPoint.value) {
    if (event.key === 'Escape') {
      event.preventDefault()
      event.stopImmediatePropagation()
      menuPoint.value = undefined
      image.value?.focus()
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      const buttons = Array.from(menu.value?.querySelectorAll<HTMLButtonElement>('button:not(:disabled)') || [])
      const index = buttons.indexOf(document.activeElement as HTMLButtonElement)
      buttons[(index + (event.key === 'ArrowDown' ? 1 : buttons.length - 1)) % buttons.length]?.focus()
    } else if (event.key === 'Tab') {
      menuPoint.value = undefined
    }
    return
  }
  if (event.ctrlKey || event.metaKey || event.altKey) return
  const activeElement = document.activeElement
  if (!root.value || !activeElement || !root.value.contains(activeElement)) return
  if (event.key === '+' || event.key === '=') {
    event.preventDefault()
    zoomIn()
  } else if (event.key === '-') {
    event.preventDefault()
    zoomOut()
  } else if (event.key === '0') {
    event.preventDefault()
    resetZoom()
  }
}

onMounted(() => {
  window.addEventListener('pointerdown', dismissMenu, true)
  window.addEventListener('keydown', keydown, true)
})

onBeforeUnmount(() => {
  operation?.abort()
  clearNoticeTimer()
  window.removeEventListener('pointerdown', dismissMenu, true)
  window.removeEventListener('keydown', keydown, true)
})

async function act(action: 'copy' | 'save') {
  if (busy.value) return
  const controller = new AbortController()
  operation = controller
  busy.value = true
  clearNoticeTimer()
  error.value = ''
  notice.value = ''
  menuPoint.value = undefined
  try {
    if (action === 'copy') {
      await copyPreviewImage(props.src, controller.signal)
    } else {
      await savePreviewImage(props.src, props.fileName, controller.signal)
    }
    if (!controller.signal.aborted) showNotice(t(action === 'copy' ? 'image.copied' : 'image.saved'))
  } catch (cause) {
    if (!controller.signal.aborted && !(cause instanceof DOMException && cause.name === 'AbortError')) {
      error.value = `${t(action === 'copy' ? 'image.copyFailed' : 'image.saveFailed')} ${cause instanceof Error ? cause.message : String(cause)}`
    }
  } finally {
    if (operation === controller) busy.value = false
  }
}

defineExpose({
  scale,
  canZoomIn,
  canZoomOut,
  zoomIn,
  zoomOut,
  resetZoom,
})
</script>

<template>
  <div
    ref="root"
    class="image-preview"
    :class="{
      'is-fullscreen': isFullscreen,
      'is-standalone-fullscreen': !isControlledFullscreen && isFullscreen,
    }"
  >
    <div v-if="!isControlledFullscreen && isFullscreen" class="image-preview-standalone-toolbar">
      <button type="button" class="image-preview-tool" :aria-label="t('image.zoomOut')" :title="t('image.zoomOut')" :disabled="!canZoomOut" @click="zoomOut">
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8h9" /></svg>
      </button>
      <button type="button" class="image-preview-tool image-preview-zoom-readout" :aria-label="t('image.zoomReset')" :title="t('image.zoomReset')" :disabled="!canZoomOut" @click="resetZoom">
        {{ zoomPercent }}%
      </button>
      <button type="button" class="image-preview-tool" :aria-label="t('image.zoomIn')" :title="t('image.zoomIn')" :disabled="!canZoomIn" @click="zoomIn">
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 3.5v9M3.5 8h9" /></svg>
      </button>
      <button type="button" class="image-preview-tool" :aria-label="t('image.exitFullscreen')" :title="t('image.exitFullscreen')" @click="standaloneFullscreen.exit()">
        <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 2.5V6H2.5M10 2.5V6h3.5M6 13.5V10H2.5M10 13.5V10h3.5" /></svg>
      </button>
    </div>

    <div ref="stage" class="image-preview-stage" @wheel.prevent="handleWheel">
      <img
        ref="image"
        class="image-preview-content"
        :class="{
          'is-pannable': canPan,
          'is-dragging': dragging,
          'is-animating': animating,
        }"
        :style="imageStyle"
        :src="src"
        :alt="alt || t('image.preview')"
        draggable="false"
        tabindex="0"
        aria-haspopup="menu"
        :aria-label="isFullscreen ? t('image.dblClickExitFullscreen') : t('image.dblClickEnterFullscreen')"
        @load="onImageLoad"
        @error="imageFailed"
        @dragstart.prevent
        @pointerdown="handlePointerDown"
        @dblclick.stop="handleDoubleClick"
        @contextmenu.prevent.stop="openMenu"
      />
    </div>

    <Transition name="image-preview-feedback">
      <p v-if="error" key="error" class="image-preview-feedback image-preview-error" role="alert">{{ error }}</p>
      <p v-else-if="notice" key="notice" class="image-preview-feedback" role="status">{{ notice }}</p>
    </Transition>

    <Teleport to="body" :disabled="isNativeFullscreen">
      <div
        v-if="menuPoint"
        ref="menu"
        class="image-preview-menu"
        role="menu"
        :aria-label="t('image.actions')"
        :style="{ left: menuPoint.x + 'px', top: menuPoint.y + 'px' }"
        @contextmenu.prevent.stop
        @click.stop
      >
        <ActionButton variant="menu" role="menuitem" :disabled="busy || !loaded" @click="act('copy')">{{ t('image.copy') }}</ActionButton>
        <ActionButton variant="menu" role="menuitem" :disabled="busy || !loaded" @click="act('save')">{{ t('image.save') }}</ActionButton>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.image-preview {
  position: relative;
  display: flex;
  flex: 1;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}

.image-preview.is-standalone-fullscreen,
.image-preview:fullscreen {
  position: fixed;
  inset: 0;
  z-index: 10000;
  width: 100%;
  height: 100%;
  background: var(--ui-dialog-background, var(--bg-primary));
}

.image-preview-standalone-toolbar {
  position: absolute;
  top: max(12px, env(safe-area-inset-top, 0px));
  right: max(12px, env(safe-area-inset-right, 0px));
  z-index: 4;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px;
  border: 1px solid var(--ui-dialog-border);
  border-radius: 12px;
  background: color-mix(in srgb, var(--ui-dialog-background, var(--bg-primary)) 88%, transparent);
  backdrop-filter: blur(8px);
  box-shadow: var(--shadow-md, 0 6px 20px rgba(0, 0, 0, 0.22));
}

.image-preview-tool {
  display: inline-grid;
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
  transition: border-color 120ms ease, background 120ms ease, color 120ms ease;
}

.image-preview-tool:hover:not(:disabled) {
  border-color: var(--border-light);
  background: var(--bg-hover);
  color: var(--text-primary);
}

.image-preview-tool:disabled { cursor: default; opacity: 0.45; }
.image-preview-tool svg { display: block; width: 14px; height: 14px; fill: none; stroke: currentColor; stroke-linecap: round; stroke-linejoin: round; stroke-width: 1.8; }
.image-preview-zoom-readout { min-width: 48px; }

.image-preview-stage {
  position: relative;
  display: flex;
  flex: 1;
  align-items: center;
  justify-content: center;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
  user-select: none;
  touch-action: none;
}

.image-preview-content {
  display: block;
  width: auto;
  height: auto;
  min-width: 0;
  min-height: 0;
  max-width: 100%;
  max-height: 100%;
  object-fit: contain;
  border-radius: 8px;
  transform-origin: center center;
  user-select: none;
  -webkit-user-drag: none;
  cursor: default;
}

.image-preview.is-fullscreen .image-preview-content { border-radius: 0; }
.image-preview-content.is-animating { transition: transform 140ms ease-out; }
.image-preview-content.is-pannable { cursor: grab; }
.image-preview-content.is-dragging { cursor: grabbing; transition: none; }

.image-preview-feedback {
  position: absolute;
  left: 50%;
  bottom: 16px;
  z-index: 3;
  max-width: min(460px, calc(100% - 32px));
  margin: 0;
  padding: 7px 14px;
  border: 1px solid var(--ui-dialog-border);
  border-radius: 999px;
  background: color-mix(in srgb, var(--ui-dialog-background, var(--bg-primary)) 92%, transparent);
  color: var(--ui-dialog-text, var(--text-primary));
  box-shadow: var(--shadow-md, 0 6px 20px rgba(0, 0, 0, 0.22));
  backdrop-filter: blur(8px);
  font-size: 13px;
  line-height: 1.4;
  text-align: center;
  overflow-wrap: anywhere;
  transform: translateX(-50%);
  pointer-events: none;
}

.image-preview-error {
  border-color: var(--ui-danger-border, rgba(239, 68, 68, 0.45));
  background: color-mix(in srgb, var(--ui-danger-background, var(--ui-dialog-background, #0b1220)) 92%, transparent);
  color: var(--ui-danger-text, #ef4444);
}

.image-preview-feedback-enter-active,
.image-preview-feedback-leave-active { transition: opacity 160ms ease, transform 160ms ease; }
.image-preview-feedback-enter-from,
.image-preview-feedback-leave-to { opacity: 0; transform: translate(-50%, 6px); }

.image-preview-menu {
  position: fixed;
  z-index: 10001;
  display: grid;
  min-width: 150px;
  padding: 5px;
  color: var(--ui-dialog-text, var(--text-primary));
  background: var(--ui-dialog-background, var(--bg-primary));
  border: 1px solid var(--ui-dialog-border);
  border-radius: var(--ui-control-radius, 8px);
  box-shadow: var(--ui-dialog-shadow);
}
</style>

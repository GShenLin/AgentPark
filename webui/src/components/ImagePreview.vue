<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { t } from '../i18n'
import { copyPreviewImage, savePreviewImage } from '../imagePreviewActions'
import ActionButton from './ActionButton.vue'

const props = defineProps<{ src: string; alt?: string; fileName?: string }>()
const emit = defineEmits<{ error: [] }>()
const zoomed = ref(false)
const loaded = ref(false)
const menu = ref<HTMLElement | null>(null)
const image = ref<HTMLImageElement | null>(null)
const menuPoint = ref<{ x: number; y: number }>()
const busy = ref(false)
const error = ref('')
const notice = ref('')
const copySupported = typeof navigator !== 'undefined' && !!navigator.clipboard?.write && typeof ClipboardItem !== 'undefined'
let operation: AbortController | undefined

function reset() {
  operation?.abort()
  zoomed.value = false
  loaded.value = false
  menuPoint.value = undefined
  busy.value = false
  error.value = ''
  notice.value = ''
}
watch(() => props.src, reset)
onBeforeUnmount(() => operation?.abort())

function imageFailed() {
  loaded.value = false
  error.value = t('image.loadFailed')
  emit('error')
}

async function openMenu(event: MouseEvent) {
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
  if (!menuPoint.value || event.isComposing) return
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
}
onMounted(() => {
  window.addEventListener('pointerdown', dismissMenu, true)
  window.addEventListener('keydown', keydown, true)
})
onBeforeUnmount(() => {
  window.removeEventListener('pointerdown', dismissMenu, true)
  window.removeEventListener('keydown', keydown, true)
})

async function act(action: 'copy' | 'save') {
  if (busy.value) return
  const controller = new AbortController()
  operation = controller
  busy.value = true
  error.value = ''
  notice.value = ''
  menuPoint.value = undefined
  try {
    if (action === 'copy') {
      if (!copySupported) throw new Error(t('image.copyUnsupported'))
      await copyPreviewImage(props.src, controller.signal)
    } else {
      await savePreviewImage(props.src, props.fileName, controller.signal)
    }
    if (!controller.signal.aborted) notice.value = t(action === 'copy' ? 'image.copied' : 'image.saved')
  } catch (cause) {
    if (!controller.signal.aborted && !(cause instanceof DOMException && cause.name === 'AbortError')) {
      error.value = `${t(action === 'copy' ? 'image.copyFailed' : 'image.saveFailed')} ${cause instanceof Error ? cause.message : String(cause)}`
    }
  } finally {
    if (operation === controller) busy.value = false
  }
}
</script>

<template>
  <div class="image-preview">
    <div class="image-preview-stage">
      <img ref="image" class="image-preview-content" :class="{ 'is-zoomed': zoomed }" :src="src" :alt="alt || t('image.preview')"
        tabindex="0" aria-haspopup="menu" :aria-label="zoomed ? t('image.zoomOut') : t('image.zoomIn')"
        @load="loaded = true" @error="imageFailed" @dblclick.stop="zoomed = !zoomed"
        @contextmenu.prevent.stop="openMenu" />
    </div>
    <p v-if="error" class="image-preview-feedback image-preview-error" role="alert">{{ error }}</p>
    <p v-else-if="notice" class="image-preview-feedback" role="status">{{ notice }}</p>
    <Teleport to="body">
      <div v-if="menuPoint" ref="menu" class="image-preview-menu" role="menu" :aria-label="t('image.actions')"
        :style="{ left: menuPoint.x + 'px', top: menuPoint.y + 'px' }" @contextmenu.prevent.stop @click.stop>
        <ActionButton variant="menu" role="menuitem" :disabled="busy || !loaded" @click="act('copy')">{{ t('image.copy') }}</ActionButton>
        <ActionButton variant="menu" role="menuitem" :disabled="busy || !loaded" @click="act('save')">{{ t('image.save') }}</ActionButton>
      </div>
    </Teleport>
  </div>
</template>

<style scoped>
.image-preview { display: flex; flex: 1; flex-direction: column; min-width: 0; min-height: 0; }
.image-preview-stage { display: grid; flex: 1; min-width: 0; min-height: 0; overflow: auto; place-items: center; }
.image-preview-content {
  display: block; min-width: 0; min-height: 0; max-width: 100%; max-height: 100%; object-fit: contain;
  border-radius: 8px; cursor: zoom-in; transition: transform 160ms ease;
}
.image-preview-content.is-zoomed { transform: scale(1.6); cursor: zoom-out; }
.image-preview-feedback { flex: none; margin: 8px 0 0; font-size: 13px; overflow-wrap: anywhere; }
.image-preview-error { color: var(--ui-danger-text, #ef4444); }
.image-preview-menu {
  position: fixed; z-index: 10001; display: grid; min-width: 150px; padding: 5px;
  color: var(--ui-dialog-text, var(--text-primary)); background: var(--ui-dialog-background, var(--bg-primary));
  border: 1px solid var(--ui-dialog-border); border-radius: var(--ui-control-radius, 8px); box-shadow: var(--ui-dialog-shadow);
}
</style>

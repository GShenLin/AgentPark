<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'

const props = defineProps<{
  storageKey: string
  resizeLabel: string
  collapsed?: boolean
}>()
const min = 320
const max = 760
const resizing = ref(false)
const width = ref(readWidth())
let startX = 0
let startWidth = 0

function readWidth() {
  if (typeof window !== 'undefined') {
    try {
      const saved = Number(window.localStorage.getItem(props.storageKey))
      if (saved >= min && saved <= max) return Math.round(saved)
    } catch { /* Width persistence is optional in private browsing. */ }
  }
  return 420
}

function resize(value: number) {
  width.value = Math.max(min, Math.min(max, Math.round(value)))
}

function save() {
  try { window.localStorage.setItem(props.storageKey, String(width.value)) }
  catch { /* Keep the current size when storage is blocked. */ }
}

function drag(event: PointerEvent) {
  resize(startWidth + startX - event.clientX)
}

function stop() {
  if (!resizing.value) return
  resizing.value = false
  window.removeEventListener('pointermove', drag)
  window.removeEventListener('pointerup', stop)
  window.removeEventListener('pointercancel', stop)
  save()
}

function start(event: PointerEvent) {
  if (event.button !== 0) return
  event.preventDefault()
  startX = event.clientX
  const pane = (event.currentTarget as HTMLElement).parentElement!
  startWidth = pane.getBoundingClientRect().width
  resizing.value = true
  window.addEventListener('pointermove', drag)
  window.addEventListener('pointerup', stop)
  window.addEventListener('pointercancel', stop)
}

function adjust(delta: number) {
  resize(width.value + delta)
  save()
}

watch(() => props.collapsed, stop)
onBeforeUnmount(stop)
</script>

<template>
  <aside class="workspace-side-pane" :class="{ 'is-resizing': resizing, 'is-collapsed': collapsed }"
    :style="{ width: collapsed ? undefined : width + 'px' }" @pointerdown.stop @click.stop>
    <div v-if="!collapsed" class="pane-resize-handle" role="separator" tabindex="0"
      aria-orientation="vertical" :aria-label="resizeLabel" :aria-valuemin="min" :aria-valuemax="max"
      :aria-valuenow="width" @pointerdown="start" @keydown.left.prevent="adjust(20)" @keydown.right.prevent="adjust(-20)" />
    <slot />
  </aside>
</template>

<style scoped>
.workspace-side-pane {
  position: relative;
  display: flex;
  flex-direction: column;
  flex: 0 0 auto;
  min-height: 0;
  min-width: 0;
  max-width: min(760px, 60vw);
  overflow: hidden;
  border-left: 1px solid var(--border-light);
  background: var(--bg-primary);
  color: var(--text-primary);
}
.workspace-side-pane.is-resizing { user-select: none; }
.pane-resize-handle {
  position: absolute;
  inset: 0 auto 0 0;
  width: 5px;
  cursor: col-resize;
  touch-action: none;
  z-index: 4;
}
.pane-resize-handle:hover, .pane-resize-handle:focus-visible, .is-resizing .pane-resize-handle {
  background: color-mix(in srgb, var(--text-accent, #3b82f6) 38%, transparent);
}
</style>

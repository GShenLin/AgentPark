<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { NodeSession } from '../nodeSessionsApi'
import { copyText } from '../clipboard'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'

const target = ref<NodeSession | null>(null)
const panel = ref<HTMLElement | null>(null)
const position = ref({ left: '0px', top: '0px' })
const copying = ref(false)
const error = ref('')
let anchor = { x: 0, y: 0 }
let trigger: HTMLElement | null = null

function positionMenu() {
  if (!panel.value) return
  const margin = 12
  const width = panel.value.offsetWidth || 180
  const height = panel.value.offsetHeight || 48
  position.value = {
    left: `${Math.max(margin, Math.min(anchor.x, window.innerWidth - width - margin))}px`,
    top: `${Math.max(margin, Math.min(anchor.y, window.innerHeight - height - margin))}px`,
  }
}

function openAt(event: MouseEvent | KeyboardEvent, session: NodeSession) {
  if (copying.value) return
  const safeId = String(session.id || '').trim()
  if (!safeId) return
  trigger = typeof HTMLElement !== 'undefined' && event.currentTarget instanceof HTMLElement
    ? event.currentTarget
    : null
  const rect = trigger?.getBoundingClientRect()
  const atPointer = event.type === 'contextmenu' && 'clientX' in event && (event.clientX || event.clientY)
  anchor = atPointer
    ? { x: event.clientX, y: event.clientY }
    : rect
      ? { x: rect.left, y: rect.bottom }
      : { x: 0, y: 0 }
  target.value = session
  error.value = ''
  void nextTick(() => {
    positionMenu()
    panel.value?.querySelector<HTMLElement>('button:not(:disabled)')?.focus({ preventScroll: true })
  })
}

function close(restoreFocus = false) {
  if (copying.value) return
  target.value = null
  error.value = ''
  if (restoreFocus) trigger?.focus({ preventScroll: true })
  trigger = null
}

async function copySessionId() {
  const current = target.value
  if (!current || copying.value) return
  copying.value = true
  error.value = ''
  try {
    await copyText(current.id)
    copying.value = false
    if (target.value === current) close(true)
  } catch (cause) {
    copying.value = false
    if (target.value === current) {
      error.value = t('nodeUi.copySessionIdFailed', {
        error: cause instanceof Error ? cause.message : String(cause),
      })
      await nextTick(positionMenu)
    }
  }
}

function onKeyDown(event: KeyboardEvent) {
  if (!target.value || event.key !== 'Escape' || event.defaultPrevented) return
  event.preventDefault()
  event.stopPropagation()
  if (!copying.value) close(true)
}

watch(panel, (element, _, onCleanup) => {
  if (!element || typeof ResizeObserver === 'undefined') return
  const observer = new ResizeObserver(positionMenu)
  observer.observe(element)
  onCleanup(() => observer.disconnect())
}, { flush: 'post' })

onMounted(() => {
  window.addEventListener('keydown', onKeyDown, true)
  window.addEventListener('resize', positionMenu)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeyDown, true)
  window.removeEventListener('resize', positionMenu)
})

defineExpose({ openAt, close })
</script>

<template>
  <Teleport to="body">
    <div v-if="target" class="node-menu-overlay" @pointerdown.self="close()" @contextmenu.self.prevent="close()">
      <section
        ref="panel"
        class="node-menu session-context-menu"
        role="menu"
        :style="position"
        :aria-label="t('nodeUi.sessionActions')"
        :aria-busy="copying"
        @pointerdown.stop
        @contextmenu.prevent
      >
        <ActionButton
          variant="menu"
          role="menuitem"
          :disabled="copying"
          :title="target.id"
          @click="copySessionId"
        >
          {{ t(copying ? 'nodeUi.copyingSessionId' : 'nodeUi.copySessionId') }}
        </ActionButton>
        <p v-if="error" class="session-context-menu-error" role="alert">{{ error }}</p>
      </section>
    </div>
  </Teleport>
</template>

<style scoped src="./agent-board/NodeContextMenu.css"></style>
<style scoped>
.session-context-menu-error {
  margin: 6px;
  color: var(--ui-danger-text, var(--text-error, #ef4444));
  font-size: 12px;
  overflow-wrap: anywhere;
}
</style>

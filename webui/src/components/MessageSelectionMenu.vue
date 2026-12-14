<script setup lang="ts">
import { nextTick, onMounted, onScopeDispose, ref, watch } from 'vue'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'

const props = defineProps<{
  anchor: { x: number; y: number }
}>()

const emit = defineEmits<{
  close: []
  sendToAgent: []
  copy: []
}>()

const overlay = ref<HTMLElement | null>(null)
const panel = ref<HTMLElement | null>(null)
const position = ref({ left: '0px', top: '0px' })

function positionMenu() {
  if (!overlay.value || !panel.value) return
  const bounds = overlay.value.getBoundingClientRect()
  const margin = 8
  const width = panel.value.offsetWidth || 168
  const height = panel.value.offsetHeight || 84
  position.value = {
    left: `${Math.max(margin, Math.min(props.anchor.x - bounds.left, bounds.width - width - margin))}px`,
    top: `${Math.max(margin, Math.min(props.anchor.y - bounds.top, bounds.height - height - margin))}px`,
  }
}

function onKeydown(event: KeyboardEvent) {
  if (event.key !== 'Escape') return
  event.preventDefault()
  event.stopPropagation()
  emit('close')
}

watch(() => props.anchor, () => { void nextTick(positionMenu) })

onMounted(() => {
  positionMenu()
  panel.value?.focus({ preventScroll: true })
  window.addEventListener('resize', positionMenu)
  window.addEventListener('keydown', onKeydown, true)
})

onScopeDispose(() => {
  window.removeEventListener('resize', positionMenu)
  window.removeEventListener('keydown', onKeydown, true)
})
</script>

<template>
  <Teleport to="body">
    <div
      ref="overlay"
      class="selection-menu-overlay"
      @pointerdown.self="emit('close')"
      @contextmenu.self.prevent="emit('close')"
    >
      <section
        ref="panel"
        class="selection-menu"
        role="menu"
        tabindex="-1"
        :style="position"
        :aria-label="t('memory.selectionSend.menuLabel')"
        @contextmenu.prevent
      >
        <ActionButton
          variant="menu"
          role="menuitem"
          @mousedown.prevent
          @click="emit('sendToAgent')"
        >
          {{ t('memory.selectionSend.sendToAgent') }}
        </ActionButton>
        <ActionButton
          variant="menu"
          role="menuitem"
          @mousedown.prevent
          @click="emit('copy')"
        >
          {{ t('memory.selectionSend.copy') }}
        </ActionButton>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.selection-menu-overlay {
  position: fixed;
  inset: 0;
  z-index: 1000;
}

.selection-menu {
  position: absolute;
  box-sizing: border-box;
  min-width: min(168px, calc(100% - 16px));
  max-width: calc(100% - 16px);
  max-height: calc(100% - 16px);
  overflow: auto;
  padding: 6px;
  border: 1px solid var(--ui-dialog-border);
  border-radius: 10px;
  background: var(--ui-dialog-background);
  color: var(--ui-dialog-text);
  box-shadow: var(--ui-dialog-shadow);
  font-size: var(--desktop-control-size, 13px);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.selection-menu:focus {
  outline: none;
}

.selection-menu :deep(.action-button.menu) {
  min-height: 32px;
  justify-content: flex-start;
  width: 100%;
}
</style>

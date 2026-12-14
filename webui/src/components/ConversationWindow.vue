<script setup lang="ts">
import { computed, inject, ref } from 'vue'
import { DEFAULT_AGENT_PANEL_SETTINGS } from '../agentPanelSettings'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import { useDialogGeometry } from '../composables/useDialogGeometry'
import { conversationWindowSettings } from './conversationWindowSettings'

defineOptions({ inheritAttrs: false })
const props = withDefaults(defineProps<{
  floating?: boolean; embedded?: boolean; size?: 'conversation' | 'utility' | 'form' | 'compact-form'; label: string
}>(), { floating: true, embedded: false, size: 'conversation' })
const emit = defineEmits<{ close: [] }>()
const panel = ref<HTMLElement | null>(null)
const geometry = useDialogGeometry(panel)
const settings = inject(conversationWindowSettings, ref(DEFAULT_AGENT_PANEL_SETTINGS))
const dimensions = computed(() => props.floating && props.size === 'conversation' ? {
  '--conversation-width': `${settings.value.width}px`, '--conversation-height': `${settings.value.height}px`,
} : {})
useDialogLifecycle(panel, computed(() => props.floating), () => emit('close'))
</script>

<template>
  <Teleport to="#app" :disabled="!floating">
    <div v-if="floating" class="conversation-backdrop" @click.self="emit('close')" />
    <aside ref="panel" v-bind="$attrs" class="conversation-window" :class="{
      'is-floating': floating, 'is-docked': !floating && !embedded, 'is-embedded': embedded,
      'desktop-glass-surface': floating && size !== 'conversation', 'chat-appearance': floating || embedded,
    }" :data-window-size="size"
      :style="dimensions" :role="floating ? 'dialog' : undefined" :aria-modal="floating ? 'true' : undefined"
      :aria-label="floating ? label : undefined" :tabindex="floating ? -1 : undefined"
      :data-flexible-dialog="floating ? '' : undefined" @pointerdown="floating && geometry.onPointerDown($event)">
      <slot />
      <span v-if="floating" class="dialog-resize-handle" aria-hidden="true" />
    </aside>
  </Teleport>
</template>

<style scoped>
.conversation-backdrop { position: fixed; inset: 0; z-index: 500; background: var(--ui-dialog-backdrop, #0005); }
.conversation-window {
  display: flex; flex-direction: column; min-height: 0; overflow: hidden; box-sizing: border-box;
}
/* Teleport does not forward a parent's scope ID to this aside. Own the
   docked height boundary here so descendants can form real scroll containers. */
.conversation-window.is-docked {
  position: absolute; top: 0; left: 0; bottom: 0; width: 560px; z-index: 110;
  background-color: var(--theme-panel-memory-panel-background-color, var(--bg-primary));
  background-image: var(--theme-panel-memory-panel-background-image, none);
  background-size: var(--theme-panel-memory-panel-background-size, cover);
  background-position: var(--theme-panel-memory-panel-background-position, center);
  background-repeat: var(--theme-panel-memory-panel-background-repeat, no-repeat);
  background-blend-mode: var(--theme-panel-memory-panel-background-blend-mode, normal);
}
.conversation-window.is-docked.collapsed { align-items: center; justify-content: center; }
.conversation-window.is-embedded { position: relative; flex: 1; width: 100%; border-radius: 14px; background: var(--theme-panel-memory-panel-background-color, var(--bg-primary)); }
.conversation-window.is-floating {
  position: fixed; inset: 0; margin: auto; z-index: 510;
  width: min(var(--conversation-width), calc(100vw - 80px)); height: min(var(--conversation-height), calc(100dvh - 80px));
  border: 1px solid var(--ui-dialog-border); border-radius: 20px; background: var(--theme-panel-memory-panel-background-color, var(--bg-primary));
  color: var(--theme-panel-memory-panel-text-primary, var(--text-primary)); box-shadow: var(--ui-dialog-shadow); outline: none;
}
.conversation-window.is-floating.desktop-glass-surface {
  width: min(980px, calc(100vw - 48px)); height: min(680px, calc(100dvh - 56px));
  border-radius: var(--desktop-panel-radius);
  background: var(--desktop-glass);
  box-shadow: var(--desktop-soft-shadow);
}
.conversation-window.is-floating[data-window-size='compact-form'] {
  width: min(440px, calc(100vw - 48px));
  height: fit-content;
  max-height: calc(100dvh - 56px);
}
.conversation-window.is-floating[data-window-size='form'] {
  width: var(--desktop-form-dialog-width);
  height: var(--desktop-form-dialog-height);
  max-height: var(--desktop-form-dialog-max-height);
}
@media (max-width: 720px) {
  .conversation-window.is-floating { width: 100%; height: 100dvh; border-radius: 0; }
  .conversation-window.is-floating.desktop-glass-surface {
    width: calc(100vw - 24px); max-height: calc(100dvh - 32px); border-radius: 14px;
  }
}
@media (max-width: 760px) {
  #app .conversation-window:is([data-window-size='form'], [data-window-size='compact-form']) {
    --form-control-font-size: var(--mobile-form-control-size);
    font-family: var(--desktop-ui-font);
  }
}
</style>

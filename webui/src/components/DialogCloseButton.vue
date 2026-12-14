<script setup lang="ts">
import { t } from '../i18n'

withDefaults(
  defineProps<{
    ariaLabel?: string
    disabled?: boolean
  }>(),
  {
    ariaLabel: '',
    disabled: false,
  },
)

const emit = defineEmits<{
  click: [event: MouseEvent]
}>()
</script>

<template>
  <button
    class="dialog-close-button"
    type="button"
    :aria-label="ariaLabel || t('common.close')"
    :disabled="disabled"
    :title="ariaLabel || t('common.close')"
    @click="emit('click', $event)"
  >
    <svg viewBox="0 0 16 16" aria-hidden="true">
      <path d="M4 4l8 8M12 4l-8 8" />
    </svg>
  </button>
</template>

<style scoped>
.dialog-close-button {
  display: grid;
  flex: 0 0 auto;
  place-items: center;
  width: 30px;
  height: 30px;
  padding: 0;
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  background: var(--bg-secondary);
  color: var(--text-secondary);
  cursor: pointer;
  transition: border-color 120ms ease, background 120ms ease, transform 120ms ease;
}

.dialog-close-button:hover {
  border-color: var(--border-light);
  background: var(--bg-hover);
  color: var(--text-primary);
}

.dialog-close-button:active {
  transform: scale(0.94);
}

.dialog-close-button:focus-visible {
  outline: 2px solid var(--ui-control-focus, var(--accent-blue));
  outline-offset: 2px;
}

.dialog-close-button:disabled {
  cursor: default;
  opacity: 0.5;
}

.dialog-close-button svg {
  display: block;
  width: 14px;
  height: 14px;
  fill: none;
  stroke: currentColor;
  stroke-linecap: round;
  stroke-width: 1.8;
}
</style>

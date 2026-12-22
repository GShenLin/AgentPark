<script setup lang="ts">
import { ref, watch } from 'vue'
import DialogCloseButton from './DialogCloseButton.vue'

defineProps<{ title: string; bottom?: boolean; preventBackdropClose?: boolean }>()
const open = defineModel<boolean>('open', { required: true })
const dialog = ref<HTMLDialogElement | null>(null)
watch([dialog, open], ([element, visible]) => {
  if (element && visible !== element.open) {
    if (visible) element.showModal()
    else element.close()
  }
}, { flush: 'post' })
</script>

<template>
  <dialog ref="dialog" class="mobile-action-sheet" :class="{ 'at-bottom': bottom }" :aria-label="title"
    @click.self="!preventBackdropClose && (open = false)" @cancel.prevent="open = false">
    <section class="sheet-surface">
      <header>
        <h2>{{ title }}</h2>
        <DialogCloseButton @click="open = false" />
      </header>
      <div class="sheet-content"><slot /></div>
    </section>
  </dialog>
</template>

<style scoped>
.mobile-action-sheet {
  --form-control-font-size: var(--mobile-form-control-size);
  width: min(440px, calc(100% - 32px));
  max-height: calc(100% - 32px);
  margin: auto;
  border: 0;
  padding: 0;
  border-radius: 16px;
  background: transparent;
  color: var(--ui-dialog-text);
  font-family: var(--desktop-ui-font);
}
.mobile-action-sheet::backdrop { background: var(--ui-dialog-backdrop); }
.mobile-action-sheet.at-bottom { margin: auto auto 0; border-radius: 18px 18px 0 0; }
.sheet-surface { background: var(--ui-dialog-background); border: 1px solid var(--ui-dialog-border); border-radius: inherit; }
header { display: flex; justify-content: space-between; align-items: center; gap: 12px; padding: 14px 16px; border-bottom: 1px solid var(--ui-dialog-divider); }
h2 { margin: 0; font-size: 17px; overflow-wrap: anywhere; }
.sheet-content { display: grid; gap: 12px; padding: 16px; }
@media (prefers-reduced-motion: no-preference) {
  .at-bottom[open] > .sheet-surface { animation: slide-in 160ms ease-out; }
  @keyframes slide-in { from { transform: translateY(100%); } }
}
@media (max-width: 760px) {
  .mobile-action-sheet { width: 100%; max-width: none; max-height: calc(100% - 24px); margin: auto 0 0; border-radius: 18px 18px 0 0; }
  header { padding-block: 10px; }
  h2 { font-size: 15px; }
  .sheet-content { gap: 8px; padding-block: 12px max(12px, env(safe-area-inset-bottom)); font-size: 14px; }
  .sheet-content :deep(.action-button.block) { min-height: 44px; }
}
</style>

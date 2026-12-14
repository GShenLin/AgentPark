<script setup lang="ts">
import { ref, useId } from 'vue'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'

defineProps<{ mobile: boolean; sendLabel: string; sendDisabled: boolean; sendIcon?: boolean; submit?: boolean }>()
defineEmits<{ send: [] }>()
const toolsOpen = ref(false)
const toolsId = useId()
function closeToolsOnEdit(event: FocusEvent) {
  if (toolsOpen.value && event.target instanceof HTMLElement && event.target.matches('textarea, [role="textbox"]')) {
    toolsOpen.value = false
  }
}
</script>

<template>
  <section @focusin="closeToolsOnEdit" :class="mobile ? ['mobile-composer-bar', { 'has-tools': $slots.tools }] : 'editor-section input-section'">
    <slot name="attachments" />
    <button v-if="mobile && $slots.tools" type="button" class="tools-toggle"
      :aria-label="t('mobile.moreActions')" :title="t('mobile.moreActions')"
      :aria-expanded="toolsOpen" :aria-controls="toolsId" @click="toolsOpen = !toolsOpen">
      <svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true">
        <path d="M12 5v14M5 12h14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" />
      </svg>
    </button>
    <slot />
    <div :class="mobile ? 'mobile-composer-actions' : 'input-actions'">
      <div v-if="$slots.tools" :hidden="mobile && !toolsOpen" :id="toolsId" class="composer-tools">
        <slot name="tools" />
      </div>
      <div class="send-actions">
        <slot name="submit-actions" />
        <ActionButton :type="submit ? 'submit' : 'button'" variant="primary" :disabled="sendDisabled"
          :aria-label="sendLabel" :title="sendLabel" @click="toolsOpen = false; $emit('send')">
          <svg v-if="mobile && sendIcon" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true">
            <path d="M12 19V5m-6 6 6-6 6 6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
          </svg>
          <template v-else>{{ sendLabel }}</template>
        </ActionButton>
      </div>
    </div>
  </section>
</template>

<style scoped src="./MessageComposerLayout.css"></style>

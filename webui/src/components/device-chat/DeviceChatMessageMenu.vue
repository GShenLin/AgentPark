<script setup lang="ts">
import { nextTick, onMounted, onScopeDispose, ref } from 'vue'
import type { ChatTranslationLanguage } from '../../deviceChatApi'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'

const props = defineProps<{
  anchor: { x: number; y: number; trigger: HTMLElement }
  hasText: boolean; hasImage: boolean; canReply: boolean; canRecall: boolean; recalling: boolean; translating: boolean
}>()
const emit = defineEmits<{ close: []; blur: []; reply: []; copy: []; copyImage: []; translate: [language: ChatTranslationLanguage]; recall: [] }>()
const target = props.anchor.trigger.closest('[role="dialog"]') ?? 'body'
const overlay = ref<HTMLElement | null>(null)
const panel = ref<HTMLElement | null>(null)
const choosingLanguage = ref(false)
const position = ref({ left: '0px', top: '0px' })

function positionMenu() {
  if (!overlay.value || !panel.value) return
  const bounds = overlay.value.getBoundingClientRect()
  const margin = 8
  position.value = {
    left: `${Math.max(margin, Math.min(props.anchor.x - bounds.left, bounds.width - panel.value.offsetWidth - margin))}px`,
    top: `${Math.max(margin, Math.min(props.anchor.y - bounds.top, bounds.height - panel.value.offsetHeight - margin))}px`,
  }
}

async function chooseLanguage() {
  choosingLanguage.value = true
  await nextTick()
  positionMenu()
  panel.value?.focus({ preventScroll: true })
}

function closeOnFocusExit(event: FocusEvent) {
  if (event.relatedTarget instanceof Node && !panel.value?.contains(event.relatedTarget)) emit('blur')
}

onMounted(() => {
  positionMenu()
  panel.value?.focus({ preventScroll: true })
  window.addEventListener('resize', positionMenu)
})
onScopeDispose(() => window.removeEventListener('resize', positionMenu))
</script>

<template>
  <Teleport :to="target">
    <div ref="overlay" class="message-menu-overlay" @pointerdown.self="emit('close')" @contextmenu.self.prevent="emit('close')">
      <section ref="panel" class="message-menu" :style="position" tabindex="-1"
        :aria-label="choosingLanguage ? '选择翻译语言' : '消息操作'"
        @contextmenu.prevent @keydown.esc.stop.prevent="emit('close')" @focusout="closeOnFocusExit">
        <template v-if="choosingLanguage">
          <p>正文将发送给豆包翻译</p>
          <ActionButton variant="menu" @click="emit('translate', 'zh')">翻译成中文</ActionButton>
          <ActionButton variant="menu" @click="emit('translate', 'en')">翻译成英文</ActionButton>
        </template>
        <template v-else>
          <ActionButton v-if="canReply" variant="menu" @click="emit('reply')">引用回复</ActionButton>
          <ActionButton v-if="hasText" variant="menu" @click="emit('copy')">复制</ActionButton>
          <ActionButton v-if="hasImage" variant="menu" @click="emit('copyImage')">{{ t('image.copy') }}</ActionButton>
          <ActionButton v-if="hasText" variant="menu" :disabled="translating" @click="chooseLanguage">
            {{ translating ? '翻译中…' : '翻译' }}
          </ActionButton>
          <DangerButton v-if="canRecall" variant="menu" :disabled="recalling" :aria-busy="recalling" @click="emit('recall')">
            {{ recalling ? '撤回中…' : '撤回' }}
          </DangerButton>
        </template>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.message-menu-overlay { position: absolute; inset: 0; z-index: 3; }
.message-menu {
  position: absolute; box-sizing: border-box; min-width: min(144px, calc(100% - 16px)); max-width: calc(100% - 16px);
  max-height: calc(100% - 16px); overflow: auto; padding: 6px; border: 1px solid var(--ui-dialog-border);
  border-radius: 10px; background: var(--ui-dialog-background); color: var(--ui-dialog-text);
  box-shadow: var(--ui-dialog-shadow); font-size: var(--desktop-control-size, 13px);
}
.message-menu:focus { outline: none; }
.message-menu :is(.action-button, .danger-button).menu { min-height: 32px; }
.message-menu p { margin: 4px 8px; color: var(--text-secondary); font-size: 12px; }
@media (pointer: coarse) {
  .message-menu :is(.action-button, .danger-button).menu { min-height: 44px; }
}
</style>

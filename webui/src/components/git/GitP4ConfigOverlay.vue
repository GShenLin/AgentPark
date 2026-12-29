<script setup lang="ts">
import { nextTick, onMounted, ref } from 'vue'
import type { PerforceConnectionConfig } from '../../api/git'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'

const props = defineProps<{
  initialConfig: PerforceConnectionConfig | null | undefined
  saving: boolean
  error: string
}>()

const emit = defineEmits<{
  (event: 'cancel'): void
  (event: 'save', config: PerforceConnectionConfig): void
}>()

const p4port = ref(props.initialConfig?.p4port || '')
const p4user = ref(props.initialConfig?.p4user || '')
const p4client = ref(props.initialConfig?.p4client || '')
const portInputRef = ref<HTMLInputElement | null>(null)

function handleBackdropMousedown() {
  if (!props.saving) emit('cancel')
}

function handleSubmit() {
  if (props.saving) return
  emit('save', {
    p4port: p4port.value.trim(),
    p4user: p4user.value.trim(),
    p4client: p4client.value.trim(),
  })
}

onMounted(async () => {
  await nextTick()
  portInputRef.value?.focus()
})
</script>

<template>
  <div class="git-confirm-backdrop" @mousedown.self="handleBackdropMousedown">
    <form
      class="git-confirm-card git-p4-card"
      role="dialog"
      aria-modal="true"
      :aria-label="t('git.p4ConfigTitle')"
      @submit.prevent="handleSubmit"
    >
      <h3>{{ t('git.p4ConfigTitle') }}</h3>
      <p>{{ t('git.p4ConfigHint') }}</p>

      <div class="git-p4-field">
        <label class="git-p4-label" for="git-p4-port-input">P4PORT</label>
        <input
          id="git-p4-port-input"
          ref="portInputRef"
          v-model="p4port"
          type="text"
          class="git-p4-input"
          autocomplete="off"
          spellcheck="false"
          :placeholder="t('git.p4PortPlaceholder')"
          :disabled="saving"
        />
      </div>

      <div class="git-p4-field">
        <label class="git-p4-label" for="git-p4-user-input">P4USER</label>
        <input
          id="git-p4-user-input"
          v-model="p4user"
          type="text"
          class="git-p4-input"
          autocomplete="off"
          spellcheck="false"
          :placeholder="t('git.p4UserPlaceholder')"
          :disabled="saving"
        />
      </div>

      <div class="git-p4-field">
        <label class="git-p4-label" for="git-p4-client-input">P4CLIENT</label>
        <input
          id="git-p4-client-input"
          v-model="p4client"
          type="text"
          class="git-p4-input"
          autocomplete="off"
          spellcheck="false"
          :placeholder="t('git.p4ClientPlaceholder')"
          :disabled="saving"
        />
      </div>

      <p v-if="error" class="git-p4-error" role="alert">{{ error }}</p>

      <div class="git-confirm-actions">
        <ActionButton compact :disabled="saving" @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" type="submit" compact :disabled="saving">
          {{ saving ? t('git.savingP4Config') : t('common.save') }}
        </ActionButton>
      </div>
    </form>
  </div>
</template>

<style scoped>
.git-p4-card {
  width: min(500px, 100%);
}

.git-p4-field {
  display: grid;
  gap: 5px;
}

.git-p4-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.git-p4-input {
  box-sizing: border-box;
  width: 100%;
  padding: 8px 10px;
  border: 1px solid var(--border-light);
  border-radius: 7px;
  background: var(--bg-primary);
  color: var(--text-primary);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 13px;
}

.git-p4-input:focus {
  outline: 2px solid var(--ui-control-focus, #3b82f6);
  outline-offset: 1px;
}

.git-p4-error {
  margin: 0;
  padding: 8px 10px;
  border-radius: 7px;
  background: rgba(239, 68, 68, 0.14);
  color: var(--ui-danger-text, #fca5a5) !important;
  font-size: 12px;
  white-space: pre-wrap;
}
</style>

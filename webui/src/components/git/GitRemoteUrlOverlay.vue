<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import type { GitRemoteInfo } from '../../api/git'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'

const props = defineProps<{
  remotes: GitRemoteInfo[]
  activeRemoteName: string
  activeRemoteUrl: string
  saving: boolean
  error: string
}>()

const emit = defineEmits<{
  (event: 'cancel'): void
  (event: 'save', payload: { remoteName: string; remoteUrl: string }): void
}>()

function resolveUrlForRemote(name: string): string {
  const matched = props.remotes.find((item) => item.name === name)
  if (matched) return matched.url
  if (name === props.activeRemoteName) return props.activeRemoteUrl
  return ''
}

const initialRemoteName = props.activeRemoteName || props.remotes[0]?.name || 'origin'
const selectedRemoteName = ref(initialRemoteName)
const urlDraft = ref(resolveUrlForRemote(initialRemoteName))
const urlInputRef = ref<HTMLInputElement | null>(null)

const hasMultipleRemotes = computed(() => props.remotes.length > 1)
const hasConfiguredRemotes = computed(() => props.remotes.length > 0)
const canSave = computed(() => !props.saving && urlDraft.value.trim().length > 0)

watch(selectedRemoteName, (nextName) => {
  urlDraft.value = resolveUrlForRemote(nextName)
})

function handleBackdropMousedown() {
  if (!props.saving) emit('cancel')
}

function handleSubmit() {
  const trimmed = urlDraft.value.trim()
  if (props.saving || !trimmed) return
  emit('save', { remoteName: selectedRemoteName.value, remoteUrl: trimmed })
}

onMounted(async () => {
  await nextTick()
  urlInputRef.value?.focus()
  urlInputRef.value?.select()
})
</script>

<template>
  <div class="git-confirm-backdrop" @mousedown.self="handleBackdropMousedown">
    <form class="git-confirm-card git-remote-card" role="dialog" aria-modal="true" :aria-label="t('git.remoteUrlTitle')" @submit.prevent="handleSubmit">
      <h3>{{ t('git.remoteUrlTitle') }}</h3>

      <div v-if="hasMultipleRemotes" class="git-remote-field">
        <label class="git-remote-label" for="git-remote-name-select">{{ t('git.remoteNameLabel') }}</label>
        <select
          id="git-remote-name-select"
          v-model="selectedRemoteName"
          class="git-remote-select"
          :disabled="saving"
        >
          <option v-for="remote in remotes" :key="remote.name" :value="remote.name">
            {{ remote.name }}
          </option>
        </select>
      </div>
      <p v-else-if="hasConfiguredRemotes">
        {{ t('git.remoteUrlCurrentHint', { name: selectedRemoteName }) }}
      </p>
      <p v-else>
        {{ t('git.noRemoteConfiguredHint', { name: selectedRemoteName }) }}
      </p>

      <div class="git-remote-field">
        <label class="git-remote-label" for="git-remote-url-input">{{ t('git.remoteUrlLabel') }}</label>
        <input
          id="git-remote-url-input"
          ref="urlInputRef"
          v-model="urlDraft"
          type="text"
          class="git-remote-input"
          autocomplete="off"
          spellcheck="false"
          :placeholder="t('git.remoteUrlPlaceholder')"
          :disabled="saving"
        />
      </div>

      <p v-if="error" class="git-remote-error" role="alert">{{ error }}</p>

      <div class="git-confirm-actions">
        <ActionButton compact :disabled="saving" @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" type="submit" compact :disabled="!canSave">
          {{ saving ? t('git.savingRemoteUrl') : t('common.save') }}
        </ActionButton>
      </div>
    </form>
  </div>
</template>

<style scoped>
.git-remote-card {
  width: min(520px, 100%);
}

.git-remote-field {
  display: grid;
  gap: 6px;
}

.git-remote-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}

.git-remote-select,
.git-remote-input {
  box-sizing: border-box;
  width: 100%;
  padding: 8px 10px;
  border: 1px solid var(--border-light);
  border-radius: 7px;
  background: var(--bg-primary);
  color: var(--text-primary);
  font: inherit;
  font-size: 13px;
}

.git-remote-input {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

.git-remote-select:focus,
.git-remote-input:focus {
  outline: 2px solid var(--ui-control-focus, #3b82f6);
  outline-offset: 1px;
}

.git-remote-error {
  margin: 0;
  padding: 8px 10px;
  border-radius: 7px;
  background: rgba(239, 68, 68, 0.14);
  color: var(--ui-danger-text, #fca5a5) !important;
  font-size: 12px;
  white-space: pre-wrap;
}
</style>

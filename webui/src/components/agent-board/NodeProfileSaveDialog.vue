<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { saveAgentProfileFromNode } from '../../api'
import { useDialogGeometry } from '../../composables/useDialogGeometry'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'

const props = defineProps<{ graphId: string; nodeId: string; nodeName: string }>()
const emit = defineEmits<{ close: [] }>()
const profileId = ref(props.nodeName.trim().replace(/[^A-Za-z0-9_-]/g, '_') || props.nodeId)
const profileName = ref(props.nodeName)
const dialog = ref<HTMLDialogElement | null>(null)
const geometry = useDialogGeometry(dialog)
const saving = ref(false)
const error = ref('')
const savedName = ref('')

onMounted(() => dialog.value?.showModal())

function close() {
  if (!saving.value) emit('close')
}

async function save() {
  if (saving.value || savedName.value) return
  const id = profileId.value.trim()
  if (!/^[A-Za-z0-9_-]+$/.test(id)) {
    error.value = t('nodeUi.invalidProfileId')
    return
  }

  saving.value = true
  error.value = ''
  try {
    const { profile } = await saveAgentProfileFromNode({
      graph_id: props.graphId,
      node_id: props.nodeId,
      profile_id: id,
      profile_name: profileName.value.trim() || id,
    })
    savedName.value = profile.name
    window.dispatchEvent(new CustomEvent('agent-profiles-changed'))
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <dialog ref="dialog" class="node-profile-save-dialog" role="dialog" aria-modal="true"
    :aria-label="t('nodeUi.saveProfile')" data-flexible-dialog @pointerdown="geometry.onPointerDown"
    @cancel.prevent="close" @keydown.esc.stop>
    <form @submit.prevent="save">
      <h2 data-dialog-drag>{{ t('nodeUi.saveProfile') }}</h2>
      <template v-if="!savedName">
        <label>
          {{ t('nodeUi.profileId') }}
          <FormTextInput v-model="profileId" :disabled="saving" required autofocus />
        </label>
        <label>
          {{ t('nodeUi.profileName') }}
          <FormTextInput v-model="profileName" :disabled="saving" />
        </label>
        <p class="profile-overwrite-hint">{{ t('nodeUi.profileOverwriteHint') }}</p>
        <p v-if="error" class="profile-error" role="alert">{{ error }}</p>
      </template>
      <p v-else role="status">{{ t('settings.savedPreset', { preset: savedName }) }}</p>
      <footer>
        <ActionButton :disabled="saving" @click="close">{{ t(savedName ? 'common.close' : 'common.cancel') }}</ActionButton>
        <ActionButton v-if="!savedName" variant="primary" type="submit" :disabled="saving">
          {{ t(saving ? 'nodeUi.saving' : 'common.save') }}
        </ActionButton>
      </footer>
    </form>
    <span class="dialog-resize-handle" aria-hidden="true" />
  </dialog>
</template>

<style scoped>
.node-profile-save-dialog {
  width: min(420px, calc(100% - 24px));
  max-height: calc(100dvh - 24px);
  margin: auto;
  padding: 16px;
  border: 1px solid var(--ui-dialog-border);
  border-radius: var(--ui-dialog-radius);
  background: var(--ui-dialog-background);
  color: var(--ui-dialog-text);
  box-shadow: var(--ui-dialog-shadow);
}
.node-profile-save-dialog::backdrop { background: var(--ui-dialog-backdrop); }
form, label { display: grid; gap: 6px; }
form { gap: 12px; }
h2, p { margin: 0; overflow-wrap: anywhere; }
h2 { font-size: 16px; }
footer { display: flex; justify-content: flex-end; gap: 8px; }
.profile-overwrite-hint, .profile-error { font-size: 12px; }
.profile-overwrite-hint { color: var(--text-secondary); }
.profile-error { color: var(--danger-color, #dc2626); }
</style>

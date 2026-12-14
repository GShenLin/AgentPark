<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, nextTick, onMounted, ref } from 'vue'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import ConversationWindow from './ConversationWindow.vue'
import DialogCloseButton from './DialogCloseButton.vue'
import FormTextInput from './FormTextInput.vue'
import WebFolderPickerDialog from './WebFolderPickerDialog.vue'

const props = defineProps<{
  busy: boolean; error: string | null; projectName?: string; initialFolder?: string; folderOptional?: boolean
}>()
const emit = defineEmits<{ create: [name: string, folder: string]; cancel: [] }>()
const name = ref('')
const folder = ref('')
const folderOpen = ref(false)
const input = ref<InstanceType<typeof FormTextInput> | null>(null)
const title = computed(() => t(props.projectName ? 'workspace.attachProjectFolder' : 'nodeUi.newGraph'))

function close() {
  if (!props.busy && !folderOpen.value) emit('cancel')
}

function submit() {
  const trimmed = props.projectName || name.value.trim()
  if (!props.busy && trimmed && (props.folderOptional || folder.value)) emit('create', trimmed, folder.value)
}

onMounted(async () => {
  await nextTick()
  input.value?.focus()
})
</script>

<template>
  <ConversationWindow size="compact-form" :label="title" @close="close">
    <form class="project-create" :aria-busy="busy" @submit.prevent="submit">
      <header class="project-create-header" data-dialog-drag>
        <h1>{{ title }}</h1>
        <DialogCloseButton :disabled="busy" @click="close" />
      </header>
      <div class="project-create-body">
        <label v-if="!projectName" class="project-create-field">
          <span>{{ t('memory.graphName') }}</span>
          <FormTextInput ref="input" v-model="name" class="project-create-name" :disabled="busy" required />
        </label>
        <div v-else class="project-create-field">
          <span>{{ t('memory.graphName') }}</span>
          <strong class="project-existing-name">{{ projectName }}</strong>
        </div>
        <div class="project-create-field">
          <span>{{ t('workspace.projectFolder') }}</span>
          <div class="project-folder-row">
            <span :title="folder" :class="{ 'folder-placeholder': !folder }">{{ folder || t('workspace.noFolderSelected') }}</span>
            <ActionButton compact :disabled="busy" @click="folderOpen = true">{{ t('workspace.chooseFolder') }}</ActionButton>
          </div>
          <p class="project-folder-hint">{{ t(folderOptional ? 'workspace.nodeProjectFolderHint' : 'workspace.projectFolderHint') }}</p>
        </div>
        <p v-if="error" class="project-create-error" role="alert">{{ appErrorMessage(error) }}</p>
      </div>
      <footer class="project-create-actions">
        <ActionButton :disabled="busy" @click="close">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" type="submit" :disabled="busy || (!projectName && !name.trim()) || (!folderOptional && !folder)">
          {{ t(busy ? 'common.saving' : projectName ? 'workspace.attachProjectFolder' : 'workspace.createProject') }}
        </ActionButton>
      </footer>
    </form>
  </ConversationWindow>
  <WebFolderPickerDialog :open="folderOpen" :initial-path="folder || initialFolder"
    :title="t('workspace.projectFolder')" @close="folderOpen = false" @select="folder = $event; folderOpen = false" />
</template>

<style scoped>
.project-create {
  display: flex;
  flex-direction: column;
  min-height: 0;
  font-size: var(--desktop-control-size);
}
.project-create-header,
.project-create-actions {
  display: flex;
  align-items: center;
  flex: 0 0 auto;
  gap: 8px;
  padding: 12px clamp(14px, 4vw, 20px);
  background: var(--desktop-chrome);
}
.project-create-header {
  justify-content: space-between;
  border-bottom: 1px solid var(--border-subtle);
}
.project-create-header h1 {
  margin: 0;
  font-size: var(--desktop-title-size);
  font-weight: var(--desktop-title-weight);
}
.project-create-body {
  display: grid;
  gap: 14px;
  min-height: 0;
  overflow: auto;
  padding: 16px clamp(14px, 4vw, 20px);
}
.project-create-field { display: grid; gap: 6px; min-width: 0; }
.project-create-field > span { font-weight: 500; }
.project-create-name:focus { outline-offset: -1px; }
.project-folder-row {
  display: flex; align-items: center; gap: 8px; min-width: 0; padding: 4px 4px 4px 10px;
  border: 1px solid var(--border-light); border-radius: var(--desktop-control-radius); background: var(--bg-secondary);
}
.project-folder-row > span { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.project-folder-row > button { flex: none; white-space: nowrap; }
.folder-placeholder { color: var(--text-secondary); }
.project-folder-hint { margin: 0; color: var(--text-secondary); font-size: var(--desktop-caption-size); line-height: 1.5; }
.project-existing-name { font-weight: 600; overflow-wrap: anywhere; }
.project-create-actions { justify-content: flex-end; flex-wrap: wrap; border-top: 1px solid var(--border-subtle); }
.project-create-error { margin: 0; color: var(--ui-danger-text, var(--accent-red)); overflow-wrap: anywhere; }
</style>

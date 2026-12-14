<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { nextTick, ref } from 'vue'
import { openGraphFolder, renameGraph, setGraphVisibility, type MobileGraph } from '../api'
import { t } from '../i18n'
import ActionButton from '../components/ActionButton.vue'
import DangerButton from '../components/DangerButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
import KnowledgeScopeEditor from '../components/KnowledgeScopeEditor.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'

const props = defineProps<{
  project: MobileGraph
  deletable: boolean
  ready: boolean
  clearMemory: (projectId: string) => Promise<void>
  deleteProject: (project: MobileGraph) => Promise<void>
}>()
const emit = defineEmits<{
  close: []
  updated: [projectId: string, changes: Partial<Pick<MobileGraph, 'name' | 'private'>>]
}>()
const name = ref(props.project.name)
const nameInput = ref<InstanceType<typeof FormTextInput> | null>(null)
const view = ref<'menu' | 'rename' | 'knowledge' | 'clear' | 'delete'>('menu')
const busy = ref(false)
const error = ref('')

function show(next: typeof view.value) {
  error.value = ''
  view.value = next
}

async function beginRename() {
  name.value = props.project.name
  show('rename')
  await nextTick()
  nameInput.value?.focus()
  nameInput.value?.select()
}

async function run(action: () => Promise<void>) {
  if (busy.value || !props.ready) return
  busy.value = true
  error.value = ''
  try {
    await action()
    emit('close')
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}

function submit() {
  const nextName = name.value.trim()
  if (props.project.editable === false || !nextName || nextName === props.project.name) return
  return run(async () => {
    const saved = await renameGraph(props.project.id, nextName)
    emit('updated', saved.id, { name: saved.name })
  })
}

function togglePrivacy() {
  return run(async () => {
    const saved = await setGraphVisibility(props.project.id, !props.project.private)
    emit('updated', saved.graph_id, { private: saved.private })
  })
}
</script>

<template>
  <MobileActionSheet :open="true" :title="view === 'knowledge' ? t('workspace.projectKnowledge') : project.name"
    @update:open="!$event && !busy && emit('close')">
    <form v-if="view === 'rename'" class="project-action-form" @submit.prevent="submit">
      <label>
        {{ t('mobile.graphName') }}
        <FormTextInput ref="nameInput" v-model="name" maxlength="240" required :disabled="busy" />
      </label>
      <div class="project-confirm-actions">
        <ActionButton :disabled="busy" @click="show('menu')">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" type="submit" :disabled="busy || !ready || !name.trim() || name.trim() === project.name">
          {{ t(busy ? 'common.saving' : 'common.save') }}
        </ActionButton>
      </div>
    </form>
    <div v-else-if="view === 'knowledge'" class="project-action-form">
      <p>{{ project.name }}</p>
      <KnowledgeScopeEditor :scope="{ graphId: project.id }" :disabled="!ready" standalone />
      <ActionButton @click="show('menu')">{{ t('common.back') }}</ActionButton>
    </div>
    <div v-else-if="view === 'clear' || view === 'delete'" class="project-action-form">
      <p>{{ t(view === 'clear' ? 'workspace.clearProjectMemoryConfirm' : 'workspace.deleteProjectConfirm', { name: project.name }) }}</p>
      <div class="project-confirm-actions">
        <ActionButton :disabled="busy" @click="show('menu')">{{ t('common.cancel') }}</ActionButton>
        <DangerButton :disabled="busy || !ready || (view === 'delete' && !deletable)"
          @click="run(() => view === 'clear' ? clearMemory(project.id) : deleteProject(project))">
          {{ t(view === 'clear' ? 'workspace.clearProjectMemory' : 'workspace.deleteProject') }}
        </DangerButton>
      </div>
    </div>
    <div v-else class="project-actions">
      <ActionButton variant="menu" :disabled="busy || !ready || project.editable === false" @click="beginRename">{{ t('workspace.renameProject') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready || !project.folder_openable"
        :aria-describedby="project.folder_openable ? undefined : 'project-folder-local'"
        @click="run(() => openGraphFolder(project.id))">
        {{ t('workspace.openProjectFolder') }}
        <small v-if="!project.folder_openable" id="project-folder-local" class="project-action-hint">{{ t('workspace.openProjectFolderLocal') }}</small>
      </ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready" @click="show('knowledge')">{{ t('workspace.projectKnowledge') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready || !project.visibility_editable" @click="togglePrivacy">
        {{ t(project.private ? 'nodeUi.makePublic' : 'nodeUi.makePrivate') }}
      </ActionButton>
      <div class="project-removal-actions">
        <DangerButton variant="menu" :disabled="busy || !ready" @click="show('clear')">{{ t('workspace.clearProjectMemory') }}</DangerButton>
        <DangerButton variant="menu" :disabled="busy || !ready || !deletable" @click="show('delete')">{{ t('workspace.deleteProject') }}</DangerButton>
      </div>
    </div>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
  </MobileActionSheet>
</template>

<style scoped>
.project-actions, .project-action-form, label { display: grid; gap: 6px; }
.project-actions :deep(button.menu) { min-height: 44px; padding: 8px 10px; text-align: start; }
.project-action-hint { display: block; margin-top: 2px; }
.project-confirm-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; }
.project-removal-actions { margin-top: 4px; padding-top: 4px; border-top: 1px solid var(--border-subtle); }
input { min-height: 44px; }
p { margin: 0; overflow-wrap: anywhere; }
[role='alert'] { color: var(--ui-danger-text); }
</style>

<script setup lang="ts">
import { cloneGithubRepository } from '../api'
import { appErrorMessage } from '../appErrorMessage'
import { isValidProjectFolderName, joinTargetPath, parseGithubRepoUrl } from '../githubRepoUrl'
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import ConversationWindow from './ConversationWindow.vue'
import DialogCloseButton from './DialogCloseButton.vue'
import FormTextInput from './FormTextInput.vue'
import WebFolderPickerDialog from './WebFolderPickerDialog.vue'

type ProjectSourceMode = 'local' | 'github'

const props = defineProps<{
  busy: boolean; error: string | null; projectName?: string; initialFolder?: string; folderOptional?: boolean
}>()
const emit = defineEmits<{ create: [name: string, folder: string]; cancel: [] }>()

const sourceMode = ref<ProjectSourceMode>('local')
const name = ref('')
const nameTouched = ref(false)
const folder = ref('')
const repoUrl = ref('')
const parentFolder = ref('')
const folderName = ref('')
const folderNameTouched = ref(false)
const folderOpen = ref(false)
const cloning = ref(false)
const cloneError = ref<string | null>(null)
const clonedCache = ref<{ key: string; path: string } | null>(null)
let unmounted = false

const nameInput = ref<InstanceType<typeof FormTextInput> | null>(null)
const repoInput = ref<InstanceType<typeof FormTextInput> | null>(null)

const title = computed(() => t(props.projectName ? 'workspace.attachProjectFolder' : 'nodeUi.newGraph'))
const isGithubMode = computed(() => !props.projectName && sourceMode.value === 'github')
const effectiveBusy = computed(() => props.busy || cloning.value)
const parsedGithubRepo = computed(() => parseGithubRepoUrl(repoUrl.value))
const trimmedFolderName = computed(() => folderName.value.trim())
const repoUrlInvalid = computed(() => !!repoUrl.value.trim() && !parsedGithubRepo.value)
const folderNameInvalid = computed(() => !!trimmedFolderName.value && !isValidProjectFolderName(trimmedFolderName.value))
const githubTargetPreview = computed(() => (
  !folderNameInvalid.value ? joinTargetPath(parentFolder.value, trimmedFolderName.value) : ''
))
const displayError = computed(() => cloneError.value || props.error)
const canSubmit = computed(() => {
  if (effectiveBusy.value) return false
  if (isGithubMode.value) {
    return !!parsedGithubRepo.value
      && !!parentFolder.value
      && !!trimmedFolderName.value
      && !folderNameInvalid.value
      && !!name.value.trim()
  }
  return (!!props.projectName || !!name.value.trim()) && (props.folderOptional || !!folder.value)
})
const submitLabel = computed(() => {
  if (cloning.value) return t('workspace.cloningProject')
  if (props.busy) return t('common.saving')
  if (props.projectName) return t('workspace.attachProjectFolder')
  return t(isGithubMode.value ? 'workspace.cloneAndCreateProject' : 'workspace.createProject')
})

function close() {
  if (!effectiveBusy.value && !folderOpen.value) emit('cancel')
}

async function setSourceMode(mode: ProjectSourceMode) {
  if (effectiveBusy.value || sourceMode.value === mode) return
  sourceMode.value = mode
  cloneError.value = null
  await nextTick()
  if (mode === 'github') repoInput.value?.focus()
  else nameInput.value?.focus()
}

function onNameInput(value: string) {
  name.value = value
  nameTouched.value = !!value.trim()
}

function onRepoUrlInput(value: string) {
  repoUrl.value = value
  cloneError.value = null
  const parsed = parseGithubRepoUrl(value)
  if (!parsed) return
  if (!folderNameTouched.value) folderName.value = parsed.repo
  if (!nameTouched.value) name.value = parsed.repo
}

function onFolderNameInput(value: string) {
  folderName.value = value
  cloneError.value = null
  folderNameTouched.value = !!value.trim()
  if (!nameTouched.value && value.trim()) name.value = value.trim()
}

function onFolderSelected(selectedPath: string) {
  if (isGithubMode.value) parentFolder.value = selectedPath
  else folder.value = selectedPath
  cloneError.value = null
  folderOpen.value = false
}

async function submit() {
  if (!canSubmit.value) return
  if (!isGithubMode.value) {
    const trimmed = props.projectName || name.value.trim()
    emit('create', trimmed, folder.value)
    return
  }

  const parsed = parsedGithubRepo.value
  if (!parsed) return
  const trimmedName = name.value.trim()
  const targetParent = parentFolder.value.trim()
  const targetFolder = trimmedFolderName.value
  const cacheKey = JSON.stringify([parsed.cloneUrl, targetParent, targetFolder])
  if (clonedCache.value?.key === cacheKey) {
    emit('create', trimmedName, clonedCache.value.path)
    return
  }

  cloning.value = true
  cloneError.value = null
  try {
    const cloned = await cloneGithubRepository(parsed.cloneUrl, targetParent, targetFolder)
    if (unmounted) return
    clonedCache.value = { key: cacheKey, path: cloned.path }
    emit('create', trimmedName, cloned.path)
  } catch (cause) {
    if (!unmounted) cloneError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    cloning.value = false
  }
}

onMounted(async () => {
  await nextTick()
  nameInput.value?.focus()
})

onBeforeUnmount(() => {
  unmounted = true
})
</script>

<template>
  <ConversationWindow size="compact-form" :label="title" @close="close">
    <form class="project-create" :aria-busy="effectiveBusy" @submit.prevent="submit">
      <header class="project-create-header" data-dialog-drag>
        <h1>{{ title }}</h1>
        <DialogCloseButton :disabled="effectiveBusy" @click="close" />
      </header>
      <div class="project-create-body">
        <div v-if="!projectName" class="project-source-switch" role="tablist" :aria-label="t('workspace.projectSource')">
          <button
            type="button"
            role="tab"
            :aria-selected="!isGithubMode"
            :class="['project-source-tab', !isGithubMode && 'is-active']"
            :disabled="effectiveBusy"
            @click="setSourceMode('local')"
          >
            {{ t('workspace.projectSourceLocal') }}
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="isGithubMode"
            :class="['project-source-tab', isGithubMode && 'is-active']"
            :disabled="effectiveBusy"
            @click="setSourceMode('github')"
          >
            {{ t('workspace.projectSourceGithub') }}
          </button>
        </div>

        <template v-if="isGithubMode">
          <label class="project-create-field">
            <span>{{ t('workspace.githubRepoUrl') }}</span>
            <FormTextInput
              ref="repoInput"
              :model-value="repoUrl"
              class="project-create-name"
              :placeholder="t('workspace.githubRepoUrlPlaceholder')"
              :disabled="effectiveBusy"
              autocomplete="off"
              required
              @update:model-value="onRepoUrlInput"
            />
            <p v-if="repoUrlInvalid" class="project-field-error" role="alert">{{ t('workspace.githubRepoUrlInvalid') }}</p>
          </label>
          <div class="project-create-field">
            <span>{{ t('workspace.githubParentFolder') }}</span>
            <div class="project-folder-row">
              <span :title="parentFolder" :class="{ 'folder-placeholder': !parentFolder }">{{ parentFolder || t('workspace.noFolderSelected') }}</span>
              <ActionButton compact :disabled="effectiveBusy" @click="folderOpen = true">{{ t('workspace.chooseFolder') }}</ActionButton>
            </div>
            <p class="project-folder-hint">{{ t('workspace.githubParentFolderHint') }}</p>
          </div>
          <label class="project-create-field">
            <span>{{ t('workspace.githubFolderName') }}</span>
            <FormTextInput
              :model-value="folderName"
              class="project-create-name"
              :placeholder="t('workspace.githubFolderNamePlaceholder')"
              :disabled="effectiveBusy"
              autocomplete="off"
              required
              @update:model-value="onFolderNameInput"
            />
            <p v-if="folderNameInvalid" class="project-field-error" role="alert">{{ t('workspace.githubFolderNameInvalid') }}</p>
            <p v-else-if="githubTargetPreview" class="project-folder-hint project-target-preview" :title="githubTargetPreview">
              {{ t('workspace.githubCloneTargetPreview', { path: githubTargetPreview }) }}
            </p>
          </label>
          <label class="project-create-field">
            <span>{{ t('memory.graphName') }}</span>
            <FormTextInput
              :model-value="name"
              class="project-create-name"
              :disabled="effectiveBusy"
              required
              @update:model-value="onNameInput"
            />
          </label>
        </template>

        <template v-else>
          <label v-if="!projectName" class="project-create-field">
            <span>{{ t('memory.graphName') }}</span>
            <FormTextInput
              ref="nameInput"
              :model-value="name"
              class="project-create-name"
              :disabled="effectiveBusy"
              required
              @update:model-value="onNameInput"
            />
          </label>
          <div v-else class="project-create-field">
            <span>{{ t('memory.graphName') }}</span>
            <strong class="project-existing-name">{{ projectName }}</strong>
          </div>
          <div class="project-create-field">
            <span>{{ t('workspace.projectFolder') }}</span>
            <div class="project-folder-row">
              <span :title="folder" :class="{ 'folder-placeholder': !folder }">{{ folder || t('workspace.noFolderSelected') }}</span>
              <ActionButton compact :disabled="effectiveBusy" @click="folderOpen = true">{{ t('workspace.chooseFolder') }}</ActionButton>
            </div>
            <p class="project-folder-hint">{{ t(folderOptional ? 'workspace.nodeProjectFolderHint' : 'workspace.projectFolderHint') }}</p>
          </div>
        </template>

        <p v-if="displayError" class="project-create-error" role="alert">{{ appErrorMessage(displayError) }}</p>
      </div>
      <footer class="project-create-actions">
        <ActionButton :disabled="effectiveBusy" @click="close">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" type="submit" :disabled="!canSubmit">
          {{ submitLabel }}
        </ActionButton>
      </footer>
    </form>
  </ConversationWindow>
  <WebFolderPickerDialog
    :open="folderOpen"
    :initial-path="isGithubMode ? (parentFolder || folder || initialFolder) : (folder || initialFolder)"
    :title="t(isGithubMode ? 'workspace.githubParentFolder' : 'workspace.projectFolder')"
    @close="folderOpen = false"
    @select="onFolderSelected"
  />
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
.project-source-switch {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  padding: 3px;
  border: 1px solid var(--border-light);
  border-radius: var(--desktop-control-radius);
  background: var(--bg-secondary);
}
.project-source-tab {
  border: 0;
  border-radius: calc(var(--desktop-control-radius) - 2px);
  padding: 6px 10px;
  background: transparent;
  color: var(--text-secondary);
  font: inherit;
  cursor: pointer;
}
.project-source-tab.is-active {
  background: color-mix(in srgb, var(--accent-blue, #3b82f6) 20%, transparent);
  color: var(--text-primary);
  font-weight: 600;
}
.project-source-tab:disabled {
  opacity: 0.5;
  cursor: not-allowed;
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
.project-target-preview { overflow-wrap: anywhere; }
.project-field-error { margin: 0; color: var(--ui-danger-text, var(--accent-red)); font-size: var(--desktop-caption-size); line-height: 1.5; }
.project-existing-name { font-weight: 600; overflow-wrap: anywhere; }
.project-create-actions { justify-content: flex-end; flex-wrap: wrap; border-top: 1px solid var(--border-subtle); }
.project-create-error { margin: 0; color: var(--ui-danger-text, var(--accent-red)); overflow-wrap: anywhere; }
</style>

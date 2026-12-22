<script setup lang="ts">
import { computed, ref, toRef, watch } from 'vue'
import { type FileItem } from '../api'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import { useDialogGeometry } from '../composables/useDialogGeometry'
import { localDirectories, type DirectoryAccess } from '../folderPickerApi'
import ActionButton from './ActionButton.vue'
import DialogCloseButton from './DialogCloseButton.vue'
import {
  canNavigateUpToRoots,
  getParentDirectory,
  shouldShowRootShortcuts,
} from './folder-picker/folderPickerNavigation'

const props = withDefaults(defineProps<{
  open: boolean
  initialPath?: string
  title?: string
  directoryAccess?: DirectoryAccess
}>(), {
  initialPath: '',
  title: '选择工作路径',
})

const emit = defineEmits<{
  close: []
  select: [path: string]
  error: [message: string]
}>()

const currentPath = ref('')
const directories = ref<FileItem[]>([])
const loading = ref(false)
const loadError = ref('')
const remoteParent = ref<string | null | undefined>(undefined)
const roots = ref<FileItem[]>([])
const showingRoots = ref(false)
const enteredPath = ref('')
const newFolderOpen = ref(false)
const newFolderName = ref('')
const createError = ref('')
const creating = ref(false)
const dialog = ref<HTMLElement | null>(null)
const geometry = useDialogGeometry(dialog)
const busy = computed(() => loading.value || creating.value)
let requestId = 0

function close() {
  if (!creating.value) emit('close')
}

useDialogLifecycle(dialog, toRef(props, 'open'), close)

const parentPath = computed(() => {
  if (showingRoots.value) return null
  return remoteParent.value === undefined ? getParentDirectory(currentPath.value) : remoteParent.value
})
const hasParentDirectory = computed(() => {
  const current = String(currentPath.value || '').trim()
  const parent = String(parentPath.value || '').trim()
  return !!parent && parent !== current
})
const canGoUpToRoots = computed(() =>
  canNavigateUpToRoots(currentPath.value, hasParentDirectory.value, showingRoots.value, roots.value),
)
const canGoUp = computed(() => hasParentDirectory.value || canGoUpToRoots.value)
const showRootShortcuts = computed(() => shouldShowRootShortcuts(currentPath.value, showingRoots.value, roots.value))
const displayedDirectories = computed(() => (showingRoots.value ? roots.value : directories.value))
const currentDisplayPath = computed(() => (showingRoots.value ? '此电脑' : currentPath.value))

async function loadDirectory(path: string) {
  const activeRequestId = ++requestId
  showingRoots.value = false
  loading.value = true
  loadError.value = ''
  try {
    const response = await (props.directoryAccess || localDirectories).list(String(path || '').trim())
    if (activeRequestId !== requestId) return
    currentPath.value = String(response.current_path || '').trim()
    enteredPath.value = currentPath.value
    remoteParent.value = 'parent_path' in response ? response.parent_path as string | null : undefined
    roots.value = Array.isArray(response.roots) ? response.roots : []
    directories.value = (Array.isArray(response.files) ? response.files : [])
      .filter((item) => item.type === 'dir')
  } catch (error: any) {
    if (activeRequestId !== requestId) return
    directories.value = []
    loadError.value = String(error?.message || error)
  } finally {
    if (activeRequestId === requestId) loading.value = false
  }
}

function openRootsView() {
  requestId += 1
  showingRoots.value = true
  loading.value = false
  loadError.value = ''
  newFolderOpen.value = false
  newFolderName.value = ''
  createError.value = ''
  currentPath.value = ''
  enteredPath.value = ''
  remoteParent.value = null
}

async function refreshRoots() {
  const activeRequestId = ++requestId
  showingRoots.value = true
  loading.value = true
  loadError.value = ''
  try {
    const response = await (props.directoryAccess || localDirectories).list('')
    if (activeRequestId !== requestId) return
    roots.value = Array.isArray(response.roots) ? response.roots : []
  } catch (error: any) {
    if (activeRequestId !== requestId) return
    loadError.value = String(error?.message || error)
  } finally {
    if (activeRequestId === requestId) loading.value = false
  }
}

function enterDirectory(path: string) {
  void loadDirectory(path)
}

function goUp() {
  if (!canGoUp.value) return
  if (hasParentDirectory.value) {
    void loadDirectory(parentPath.value || '')
    return
  }
  if (canGoUpToRoots.value) openRootsView()
}

function refresh() {
  if (showingRoots.value) {
    void refreshRoots()
    return
  }
  void loadDirectory(currentPath.value)
}

function selectCurrentDirectory() {
  if (showingRoots.value) return
  const selectedPath = String(currentPath.value || '').trim()
  if (!selectedPath) return
  emit('select', selectedPath)
}

async function createFolder() {
  if (busy.value || showingRoots.value || !currentPath.value || !newFolderName.value.trim()) return
  const version = requestId
  creating.value = true
  createError.value = ''
  try {
    const created = await (props.directoryAccess || localDirectories).create(currentPath.value, newFolderName.value)
    if (version !== requestId || !props.open) return
    showingRoots.value = false
    newFolderOpen.value = false
    newFolderName.value = ''
    creating.value = false
    await loadDirectory(created.path)
  } catch (cause) {
    if (version === requestId) createError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    if (version === requestId) creating.value = false
  }
}

watch(
  () => [props.open, props.directoryAccess] as const,
  ([open]) => {
    showingRoots.value = false
    newFolderOpen.value = false
    newFolderName.value = ''
    createError.value = ''
    creating.value = false
    if (!open) {
      requestId += 1
      return
    }
    void loadDirectory(String(props.initialPath || '').trim())
  },
  { immediate: true },
)

watch(loadError, (message) => {
  if (message) emit('error', message)
})
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="folder-picker-backdrop" @mousedown.self="close">
      <section ref="dialog" class="folder-picker-dialog" role="dialog" aria-modal="true" :aria-label="title" tabindex="-1"
        data-flexible-dialog @pointerdown="geometry.onPointerDown">
        <header class="folder-picker-head">
          <div class="folder-picker-heading">
            <div class="folder-picker-title">{{ title }}</div>
            <div class="folder-picker-current" :title="currentDisplayPath">{{ currentDisplayPath || '加载路径中...' }}</div>
          </div>
          <DialogCloseButton aria-label="关闭目录选择" :disabled="creating" @click="close" />
        </header>

        <div class="folder-picker-toolbar">
          <ActionButton compact :disabled="busy || !canGoUp" @click="goUp">
            ↑ 上一级
          </ActionButton>
          <ActionButton compact :disabled="busy" @click="refresh">刷新</ActionButton>
          <ActionButton compact :disabled="busy || !!loadError || showingRoots || !currentPath" @click="newFolderOpen = !newFolderOpen; createError = ''">新建文件夹</ActionButton>
        </div>
        <form v-if="newFolderOpen" class="folder-picker-create" @submit.prevent="createFolder">
          <label for="folder-picker-name">文件夹名称</label>
          <div class="folder-picker-create-row">
            <input id="folder-picker-name" v-model="newFolderName" :disabled="creating" placeholder="输入新文件夹名称" autocomplete="off" />
            <ActionButton compact variant="primary" type="submit" :disabled="busy || !newFolderName.trim()">{{ creating ? '创建中…' : '创建并进入' }}</ActionButton>
          </div>
          <div v-if="createError" role="alert" class="folder-picker-create-error">{{ createError }}</div>
        </form>
        <form v-if="directoryAccess" class="folder-picker-toolbar" @submit.prevent="!busy && loadDirectory(enteredPath)">
          <input v-model="enteredPath" :disabled="busy" aria-label="远程目录路径" placeholder="输入远端绝对目录" />
          <ActionButton compact type="submit" :disabled="busy">前往</ActionButton>
        </form>
        <div v-if="showRootShortcuts" class="folder-picker-toolbar folder-picker-roots">
          <ActionButton v-for="root in roots" :key="root.path" compact :disabled="busy" @click="enterDirectory(root.path)">{{ root.name }}</ActionButton>
        </div>

        <div class="folder-picker-body">
          <div v-if="loading" class="folder-picker-status">正在读取文件夹...</div>
          <div v-else-if="loadError" class="folder-picker-status error">
            <span>{{ loadError }}</span>
            <ActionButton compact @click="refresh">重试</ActionButton>
          </div>
          <div v-else-if="displayedDirectories.length === 0" class="folder-picker-status">
            {{ showingRoots ? '未找到可用磁盘或根目录。' : '当前路径下没有子文件夹。' }}
          </div>
          <template v-else>
            <button
              v-for="directory in displayedDirectories"
              :key="directory.path"
              class="folder-picker-directory"
              type="button"
              :title="directory.path"
              :disabled="creating"
              @click="enterDirectory(directory.path)"
            >
              <span class="folder-picker-icon">▰</span>
              <span class="folder-picker-name">{{ directory.name }}</span>
              <span class="folder-picker-enter">›</span>
            </button>
          </template>
        </div>

        <footer class="folder-picker-actions">
          <ActionButton :disabled="creating" @click="close">取消</ActionButton>
          <ActionButton
            variant="primary"
            :disabled="busy || !!loadError || showingRoots || !currentPath"
            @click="selectCurrentDirectory"
          >
            选择当前文件夹
          </ActionButton>
        </footer>
        <span class="dialog-resize-handle" aria-hidden="true" />
      </section>
    </div>
  </Teleport>
</template>

<style scoped src="./folder-picker/folderPicker.css"></style>

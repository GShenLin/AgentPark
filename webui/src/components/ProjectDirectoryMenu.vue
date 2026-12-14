<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { GraphInfo } from '../api'
import { t } from '../i18n'
import { canDeleteProject } from '../projectDeletion'
import ActionButton from './ActionButton.vue'
import DangerButton from './DangerButton.vue'

type ConfirmAction = 'clear' | 'delete'
const props = defineProps<{
  openFolder: (project: GraphInfo) => Promise<void>
  togglePrivacy: (project: GraphInfo) => Promise<void>
  clearMemory: (project: GraphInfo) => Promise<void>
  deleteProject: (project: GraphInfo) => Promise<void>
}>()
const emit = defineEmits<{ rename: [project: GraphInfo]; openKnowledge: [project: GraphInfo] }>()
const target = ref<GraphInfo | null>(null)
const confirming = ref<ConfirmAction | null>(null)
const panel = ref<HTMLElement | null>(null)
const position = ref({ left: '0px', top: '0px' })
const busy = ref(false)
const error = ref('')
let anchor = { x: 0, y: 0 }
let trigger: HTMLElement | null = null

function positionMenu() {
  if (!panel.value) return
  const margin = 12
  position.value = {
    left: `${Math.max(margin, Math.min(anchor.x, window.innerWidth - panel.value.offsetWidth - margin))}px`,
    top: `${Math.max(margin, Math.min(anchor.y, window.innerHeight - panel.value.offsetHeight - margin))}px`,
  }
}

function openAt(event: MouseEvent | KeyboardEvent, project: GraphInfo) {
  if (busy.value) return
  trigger = event.currentTarget as HTMLElement
  const rect = trigger.getBoundingClientRect()
  const atPointer = event.type === 'contextmenu' && event instanceof MouseEvent && (event.clientX || event.clientY)
  anchor = atPointer ? { x: event.clientX, y: event.clientY } : { x: rect.left, y: rect.bottom }
  target.value = project
  choose(null)
}

function close(restoreFocus = false) {
  if (busy.value) return
  target.value = null
  if (restoreFocus) trigger?.focus({ preventScroll: true })
  trigger = null
}

function choose(action: ConfirmAction | null) {
  confirming.value = action
  error.value = ''
  void nextTick(() => {
    positionMenu()
    panel.value?.querySelector<HTMLElement>('button:not(:disabled)')?.focus({ preventScroll: true })
  })
}

function rename(project: GraphInfo) {
  close()
  emit('rename', project)
}

function openKnowledge(project: GraphInfo) {
  close(true)
  emit('openKnowledge', project)
}

async function run(project: GraphInfo, action: (project: GraphInfo) => Promise<void>) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    await action(project)
    busy.value = false
    close(true)
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
    await nextTick(positionMenu)
  } finally {
    busy.value = false
  }
}

function onKeyDown(event: KeyboardEvent) {
  if (!target.value || event.key !== 'Escape' || event.defaultPrevented) return
  event.preventDefault()
  if (busy.value) return
  if (confirming.value) choose(null)
  else close(true)
}

watch(panel, (element, _, onCleanup) => {
  if (!element) return
  const observer = new ResizeObserver(positionMenu)
  observer.observe(element)
  onCleanup(() => observer.disconnect())
}, { flush: 'post' })
onMounted(() => {
  document.addEventListener('keydown', onKeyDown)
  window.addEventListener('resize', positionMenu)
})
onBeforeUnmount(() => {
  document.removeEventListener('keydown', onKeyDown)
  window.removeEventListener('resize', positionMenu)
})
defineExpose({ openAt })
</script>

<template>
  <Teleport to="body">
    <div v-if="target" class="node-menu-overlay" @pointerdown.self="close()" @contextmenu.self.prevent="close()">
      <section ref="panel" class="node-menu project-directory-menu" :style="position" :aria-label="t('workspace.projectActions')"
        :aria-busy="busy" @contextmenu.prevent>
        <template v-if="!confirming">
          <ActionButton variant="menu" :disabled="busy || target.editable === false" @click="rename(target)">{{ t('workspace.renameProject') }}</ActionButton>
          <ActionButton variant="menu" :disabled="busy" @click="run(target, openFolder)">{{ t('workspace.openProjectFolder') }}</ActionButton>
          <ActionButton variant="menu" :disabled="busy" @click="openKnowledge(target)">{{ t('workspace.projectKnowledge') }}</ActionButton>
          <ActionButton variant="menu" :disabled="busy || !target.visibility_editable" @click="run(target, togglePrivacy)">
            {{ t(target.private ? 'nodeUi.makePublic' : 'nodeUi.makePrivate') }}
          </ActionButton>
          <div class="node-menu-removal">
            <DangerButton variant="menu" :disabled="busy" @click="choose('clear')">{{ t('workspace.clearProjectMemory') }}</DangerButton>
            <DangerButton class="node-menu-delete" variant="menu" :disabled="busy || !canDeleteProject(target)" @click="choose('delete')">
              {{ t('workspace.deleteProject') }}
            </DangerButton>
          </div>
        </template>
        <div v-else class="node-menu-confirm-removal">
          <p>{{ t(confirming === 'clear' ? 'workspace.clearProjectMemoryConfirm' : 'workspace.deleteProjectConfirm', { name: target.name || target.id }) }}</p>
          <div class="node-menu-removal-actions">
            <ActionButton compact :disabled="busy" @click="choose(null)">{{ t('common.cancel') }}</ActionButton>
            <DangerButton compact :disabled="busy" @click="run(target, confirming === 'clear' ? clearMemory : deleteProject)">
              {{ t(confirming === 'clear' ? 'workspace.clearProjectMemory' : 'workspace.deleteProject') }}
            </DangerButton>
          </div>
        </div>
        <p v-if="error" class="project-action-error" role="alert">{{ error }}</p>
      </section>
    </div>
  </Teleport>
</template>

<style scoped src="./agent-board/NodeContextMenu.css"></style>
<style scoped>
.project-action-error { margin: 6px; color: var(--ui-danger-text); font-size: 12px; overflow-wrap: anywhere; }
</style>

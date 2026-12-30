<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { AgentGroupChat } from '../groups/groupApi'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import DangerButton from './DangerButton.vue'
import FormTextInput from './FormTextInput.vue'
import SelectionButton from './SelectionButton.vue'

const props = withDefaults(defineProps<{
  projectId: string | null
  chats: readonly AgentGroupChat[]
  activeChatId?: string | null
  activeChatGraphId?: string | null
  nodeNames?: Readonly<Record<string, string>>
  canManage: boolean
  hasNodes: boolean
  busy: boolean
  renameChat?: (graphId: string, chat: AgentGroupChat, name: string) => Promise<unknown>
  dissolveChat?: (graphId: string, chat: AgentGroupChat) => Promise<unknown>
}>(), {
  activeChatId: null,
  activeChatGraphId: null,
  nodeNames: () => ({}),
})

const emit = defineEmits<{
  open: [graphId: string, chat: AgentGroupChat]
  startGroupChat: [graphId: string]
}>()

const collapsed = ref(false)
const editingChatId = ref<string | null>(null)
const nameDraft = ref('')
const renameError = ref('')
const savingName = ref(false)
const renameInputs = ref<InstanceType<typeof FormTextInput>[]>([])

const menuEl = ref<HTMLElement | null>(null)
const menuChat = ref<AgentGroupChat | null>(null)
const menuLeft = ref(0)
const menuTop = ref(0)
const confirmingDelete = ref(false)
const deleting = ref(false)
const deleteError = ref('')

const canOpenMenu = computed(() => props.canManage && !props.busy && (!!props.renameChat || !!props.dissolveChat))

function memberSummary(chat: AgentGroupChat) {
  const names = chat.members.map(member => props.nodeNames[member.node_id] || member.node_id)
  return names.join('、')
}

function chatTooltip(chat: AgentGroupChat) {
  const members = memberSummary(chat)
  return members ? `${chat.name} · ${members}` : chat.name
}

function isActiveChat(chat: AgentGroupChat) {
  return !!props.projectId && props.activeChatGraphId === props.projectId && props.activeChatId === chat.id
}

function updateMenuPosition() {
  const menu = menuEl.value
  if (!menu) return
  const width = menu.offsetWidth || 180
  const height = menu.offsetHeight || 72
  const margin = 12
  menuLeft.value = Math.max(margin, Math.min(menuLeft.value, window.innerWidth - width - margin))
  menuTop.value = Math.max(margin, Math.min(menuTop.value, window.innerHeight - height - margin))
}

function closeMenu() {
  if (deleting.value) return
  menuChat.value = null
  confirmingDelete.value = false
  deleteError.value = ''
}

function openMenu(event: MouseEvent | KeyboardEvent, chat: AgentGroupChat) {
  if (!canOpenMenu.value) return
  event.preventDefault()
  confirmingDelete.value = false
  deleteError.value = ''
  menuChat.value = chat
  const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const point = event instanceof MouseEvent && (event.clientX || event.clientY)
    ? { x: event.clientX, y: event.clientY }
    : { x: bounds.left, y: bounds.bottom }
  menuLeft.value = point.x
  menuTop.value = point.y
  void nextTick(() => {
    updateMenuPosition()
    menuEl.value?.querySelector<HTMLButtonElement>('button:not(:disabled)')?.focus()
  })
}

async function beginRename(chat: AgentGroupChat) {
  if (!props.canManage || props.busy || !props.renameChat || savingName.value) return
  closeMenu()
  editingChatId.value = chat.id
  nameDraft.value = chat.name
  renameError.value = ''
  await nextTick()
  renameInputs.value[0]?.focus()
  renameInputs.value[0]?.select()
}

function requestInlineRename(event: MouseEvent | KeyboardEvent, chat: AgentGroupChat) {
  if (!props.canManage || props.busy || !props.renameChat) return
  if ('button' in event && event.button !== 0) return
  event.preventDefault()
  void beginRename(chat)
}

async function commitRename() {
  const id = editingChatId.value
  const projectId = props.projectId
  if (!id || !projectId || savingName.value || !props.renameChat) return
  const chat = props.chats.find(item => item.id === id)
  const name = nameDraft.value.trim()
  if (!chat || !name || name === chat.name) {
    editingChatId.value = null
    renameError.value = ''
    return
  }
  savingName.value = true
  renameError.value = ''
  try {
    await props.renameChat(projectId, chat, name)
    editingChatId.value = null
  } catch (error) {
    renameError.value = error instanceof Error ? error.message : String(error)
  } finally {
    savingName.value = false
  }
}

function onRenameKeydown(event: KeyboardEvent) {
  if (event.isComposing || (event.key !== 'Enter' && event.key !== 'Escape')) return
  event.stopPropagation()
  event.preventDefault()
  if (event.key === 'Enter') void commitRename()
  else if (!savingName.value) {
    editingChatId.value = null
    renameError.value = ''
  }
}

function requestDelete() {
  confirmingDelete.value = true
  deleteError.value = ''
  void nextTick(() => {
    updateMenuPosition()
    menuEl.value?.querySelector<HTMLButtonElement>('.node-menu-cancel-removal')?.focus()
  })
}

function cancelDelete() {
  if (deleting.value) return
  confirmingDelete.value = false
  deleteError.value = ''
  void nextTick(updateMenuPosition)
}

async function confirmDelete() {
  const chat = menuChat.value
  const projectId = props.projectId
  if (!chat || !projectId || !props.dissolveChat || deleting.value) return
  deleting.value = true
  deleteError.value = ''
  try {
    await props.dissolveChat(projectId, chat)
    menuChat.value = null
    confirmingDelete.value = false
  } catch (error) {
    deleteError.value = error instanceof Error ? error.message : String(error)
    void nextTick(updateMenuPosition)
  } finally {
    deleting.value = false
  }
}

function onWindowKeyDown(event: KeyboardEvent) {
  if (event.key !== 'Escape' || event.defaultPrevented || !menuChat.value) return
  event.preventDefault()
  if (confirmingDelete.value) cancelDelete()
  else closeMenu()
}

function attachMenuListeners() {
  if (typeof document !== 'undefined') document.addEventListener('keydown', onWindowKeyDown)
  if (typeof window !== 'undefined') window.addEventListener('resize', updateMenuPosition)
}

function detachMenuListeners() {
  if (typeof document !== 'undefined') document.removeEventListener('keydown', onWindowKeyDown)
  if (typeof window !== 'undefined') window.removeEventListener('resize', updateMenuPosition)
}

watch(menuChat, (current, previous) => {
  if (current && !previous) attachMenuListeners()
  else if (!current && previous) detachMenuListeners()
})

onBeforeUnmount(detachMenuListeners)
</script>

<template>
  <div v-if="projectId" class="directory-group-chats" data-directory-section="group-chats">
    <div class="directory-subsection-head">
      <button
        type="button"
        class="directory-subsection-toggle"
        data-directory-no-drag
        :aria-expanded="!collapsed"
        :aria-label="t(collapsed ? 'groupChat.expandSection' : 'groupChat.collapseSection')"
        @click="collapsed = !collapsed"
      >
        <svg viewBox="0 0 16 16" aria-hidden="true">
          <path :d="collapsed ? 'M6 4l4 4-4 4' : 'M4 6l4 4 4-4'" />
        </svg>
        <span class="directory-subsection-title">{{ t('groupChat.section') }}</span>
        <span v-if="chats.length" class="directory-subsection-count">{{ chats.length }}</span>
      </button>
      <button
        v-if="canManage && hasNodes"
        type="button"
        class="directory-subsection-add"
        data-directory-no-drag
        :disabled="busy"
        :title="t('groupChat.start')"
        :aria-label="t('groupChat.start')"
        @click="emit('startGroupChat', projectId)"
      >
        <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true">
          <path d="M8 3.5v9m-4.5-4.5h9" />
        </svg>
      </button>
    </div>
    <div v-show="!collapsed" class="directory-group-chat-list">
      <template v-if="chats.length">
        <div
          v-for="chat in chats"
          :key="chat.id"
          class="directory-group-chat-row"
          :data-directory-group-chat-id="chat.id"
        >
          <div v-if="editingChatId === chat.id" class="directory-rename-editor">
            <FormTextInput
              ref="renameInputs"
              v-model="nameDraft"
              :readonly="savingName"
              maxlength="120"
              :aria-label="t('groupChat.rename')"
              :aria-invalid="!!renameError"
              @keydown="onRenameKeydown"
              @blur="commitRename"
            />
            <p v-if="renameError" class="directory-error" role="alert">{{ renameError }}</p>
          </div>
          <SelectionButton
            v-else
            class="directory-link directory-group-chat-link"
            :disabled="busy"
            :active="isActiveChat(chat)"
            :aria-current="isActiveChat(chat) ? 'page' : undefined"
            :title="chatTooltip(chat)"
            @click="emit('open', projectId, chat)"
            @dblclick="requestInlineRename($event, chat)"
            @keydown.f2="requestInlineRename($event, chat)"
            @contextmenu="openMenu($event, chat)"
            @keydown.shift.f10="openMenu($event, chat)"
          >
            <svg class="directory-chat-icon" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M2.5 4.25A1.75 1.75 0 0 1 4.25 2.5h5.5A1.75 1.75 0 0 1 11.5 4.25v3.5A1.75 1.75 0 0 1 9.75 9.5H6.2l-2.3 1.75V9.5h-.15A1.25 1.25 0 0 1 2.5 8.25z" />
              <path d="M11.5 6h.75A1.25 1.25 0 0 1 13.5 7.25v3.25A1.25 1.25 0 0 1 12.25 11.75h-.45v1.5l-1.9-1.5H7.25A1.25 1.25 0 0 1 6 10.5v-1" />
            </svg>
            <span class="directory-label">{{ chat.name }}</span>
            <span class="directory-chat-members" :aria-label="t('groupChat.memberCount', { count: chat.members.length })">
              {{ chat.members.length }}
            </span>
          </SelectionButton>
        </div>
      </template>
      <p v-else class="directory-group-chat-empty">{{ t('groupChat.emptyList') }}</p>
    </div>

    <Teleport v-if="menuChat" to="body">
      <div class="node-menu-overlay" @pointerdown="closeMenu" @contextmenu.prevent="closeMenu">
        <section
          ref="menuEl"
          class="node-menu"
          :style="{ left: `${menuLeft}px`, top: `${menuTop}px` }"
          @pointerdown.stop
          @contextmenu.prevent
        >
          <ActionButton
            v-if="renameChat"
            variant="menu"
            :disabled="deleting || confirmingDelete"
            @click="beginRename(menuChat)"
          >
            {{ t('groupChat.rename') }}
          </ActionButton>
          <div v-if="dissolveChat" class="node-menu-removal">
            <DangerButton
              v-if="!confirmingDelete"
              class="node-menu-delete"
              variant="menu"
              :disabled="deleting"
              @click="requestDelete"
            >
              {{ t('groupChat.delete') }}
            </DangerButton>
            <div v-else class="node-menu-confirm-removal">
              <p>{{ t('groupChat.deleteConfirm', { name: menuChat.name }) }}</p>
              <div class="node-menu-removal-actions">
                <ActionButton class="node-menu-cancel-removal" compact :disabled="deleting" @click="cancelDelete">
                  {{ t('nodeUi.cancel') }}
                </ActionButton>
                <DangerButton compact :disabled="deleting" @click="confirmDelete">
                  {{ t(deleting ? 'groupChat.deleting' : 'groupChat.confirmDelete') }}
                </DangerButton>
              </div>
              <p v-if="deleteError" role="alert">{{ deleteError }}</p>
            </div>
          </div>
        </section>
      </div>
    </Teleport>
  </div>
</template>

<style scoped src="./agent-board/NodeContextMenu.css"></style>
<style scoped>
.directory-group-chats {
  margin-top: 10px;
  padding-top: 8px;
  border-top: 1px dashed var(--border-subtle);
}
.directory-subsection-head {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: 0 2px 4px;
}
.directory-subsection-toggle {
  flex: 1;
  min-width: 0;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 6px;
  border: 0;
  border-radius: 6px;
  color: var(--text-secondary);
  background: transparent;
  font: inherit;
  font-size: var(--desktop-caption-size);
  font-weight: 500;
  cursor: pointer;
  text-align: left;
}
.directory-subsection-toggle:hover {
  color: var(--text-primary);
  background: var(--bg-hover);
}
.directory-subsection-toggle svg {
  flex: none;
  width: 12px;
  height: 12px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.directory-subsection-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.directory-subsection-count {
  flex: none;
  padding: 0 5px;
  border-radius: 999px;
  font-size: 10px;
  line-height: 1.6;
  color: var(--text-secondary);
  background: color-mix(in srgb, var(--text-primary) 8%, transparent);
}
.directory-subsection-add {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  color: var(--text-secondary);
  background: transparent;
  cursor: pointer;
}
.directory-subsection-add:hover:not(:disabled) {
  color: var(--text-primary);
  background: var(--bg-hover);
}
.directory-subsection-add:disabled {
  opacity: 0.45;
  cursor: default;
}
.directory-subsection-add svg {
  width: 13px;
  height: 13px;
}
.directory-group-chat-list {
  display: grid;
  align-content: start;
  gap: 3px;
}
.directory-group-chat-row {
  display: flex;
  min-width: 0;
}
.directory-group-chat-link {
  flex: 1;
  min-width: 0;
  --ui-selection-radius: var(--desktop-control-radius);
  --ui-selection-height: 31px;
  --ui-selection-label-weight: 400;
  --ui-selection-text: var(--text-primary);
  --ui-selection-hover-border: transparent;
  --ui-selection-active-background: var(--bg-primary);
  --ui-selection-active-border: var(--border-subtle);
  --ui-selection-active-text: var(--text-primary);
}
.directory-group-chat-link.active {
  font-weight: 500;
  box-shadow: var(--shadow-sm);
}
.directory-group-chat-link :deep(.selection-button__label) {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.directory-chat-icon {
  flex: none;
  width: 14px;
  height: 14px;
  color: var(--text-secondary);
}
.directory-group-chat-link .directory-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.directory-chat-members {
  flex: none;
  padding: 0 5px;
  border-radius: 999px;
  font-size: 10px;
  line-height: 1.5;
  color: var(--text-secondary);
  background: color-mix(in srgb, var(--text-primary) 7%, transparent);
}
.directory-group-chat-empty {
  margin: 2px 10px 4px;
  font-size: 11px;
  color: var(--text-secondary);
}
.directory-rename-editor {
  flex: 1;
  min-width: 0;
  --ui-control-height: 31px;
}
.directory-rename-editor .form-text-input {
  padding-block: 4px;
}
.directory-error {
  margin: 6px 10px;
  font-size: 12px;
  color: var(--ui-danger-text);
  overflow-wrap: anywhere;
}
</style>

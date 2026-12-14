<script setup lang="ts">
import { defineAsyncComponent, inject, ref, watch } from 'vue'
import { appErrorMessage } from '../appErrorMessage'
import { copyText } from '../clipboard'
import { useGlobalState } from '../composables/useGlobalState'
import { memoryDeleteDisabled } from './memoryActionPolicy'
import MessageSelectionMenu from './MessageSelectionMenu.vue'
import {
  readSelectionFromContainer,
  SelectionSideChatOpenKey,
  type SelectionSideChatRequest,
} from './selectionSend'

const SelectionSideChatPanel = defineAsyncComponent(() => import('./SelectionSideChatPanel.vue'))

const props = defineProps<{
  container: HTMLElement | null
  graphId?: string
  nodeId?: string
}>()

const deleteDisabled = inject(memoryDeleteDisabled, null)
const openWorkspaceSideChat = inject(SelectionSideChatOpenKey, null)
const { lastError } = useGlobalState()

const menuState = ref<{ text: string; anchor: { x: number; y: number } } | null>(null)
const fallbackRequest = ref<SelectionSideChatRequest | null>(null)

function isEditableTarget(target: EventTarget | null) {
  return target instanceof HTMLElement && !!target.closest('input, textarea, [contenteditable="true"], select')
}

function onContextMenu(event: MouseEvent) {
  if (deleteDisabled?.value || isEditableTarget(event.target)) return
  const selectedText = readSelectionFromContainer(props.container)
  if (!selectedText) return
  event.preventDefault()
  event.stopPropagation()
  menuState.value = {
    text: selectedText,
    anchor: { x: event.clientX, y: event.clientY },
  }
}

function closeMenu() {
  menuState.value = null
}

function openSideChat() {
  const current = menuState.value
  menuState.value = null
  if (!current?.text) return
  if (openWorkspaceSideChat) {
    openWorkspaceSideChat({
      text: current.text,
      sourceGraphId: props.graphId,
      sourceNodeId: props.nodeId,
    })
    return
  }
  fallbackRequest.value = {
    text: current.text,
    sourceGraphId: props.graphId,
    sourceNodeId: props.nodeId,
    nonce: Date.now(),
  }
}

async function copySelectedText() {
  const current = menuState.value
  menuState.value = null
  if (!current?.text) return
  try {
    await copyText(current.text)
  } catch (error) {
    lastError.value = appErrorMessage(error)
  }
}

watch(() => props.container, (el, _, onCleanup) => {
  menuState.value = null
  if (!el || typeof el.addEventListener !== 'function') return
  el.addEventListener('contextmenu', onContextMenu)
  onCleanup(() => {
    el.removeEventListener('contextmenu', onContextMenu)
  })
}, { immediate: true })
</script>

<template>
  <MessageSelectionMenu
    v-if="menuState"
    :anchor="menuState.anchor"
    @close="closeMenu"
    @send-to-agent="openSideChat"
    @copy="copySelectedText"
  />
  <Teleport v-if="fallbackRequest" to="body">
    <SelectionSideChatPanel
      docked
      :request="fallbackRequest"
      @close="fallbackRequest = null"
    />
  </Teleport>
</template>

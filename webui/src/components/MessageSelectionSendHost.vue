<script setup lang="ts">
import { defineAsyncComponent, inject, ref, watch } from 'vue'
import { appErrorMessage } from '../appErrorMessage'
import { copyText } from '../clipboard'
import { useGlobalState } from '../composables/useGlobalState'
import { mobileWorkspaceKey } from '../mobile/mobileWorkspaceContext'
import { memoryDeleteDisabled } from './memoryActionPolicy'
import MessageSelectionMenu from './MessageSelectionMenu.vue'
import {
  isTouchInitiatedContextMenu,
  readSelectionFromContainer,
  SelectionSideChatOpenKey,
  type ContextMenuTouchState,
  type SelectionSideChatRequest,
} from './selectionSend'

const SelectionSideChatPanel = defineAsyncComponent(() => import('./SelectionSideChatPanel.vue'))

const props = defineProps<{
  container: HTMLElement | null
  graphId?: string
  nodeId?: string
}>()

const mobile = inject(mobileWorkspaceKey, false)
const deleteDisabled = inject(memoryDeleteDisabled, null)
const openWorkspaceSideChat = inject(SelectionSideChatOpenKey, null)
const { lastError } = useGlobalState()

const menuState = ref<{ text: string; anchor: { x: number; y: number } } | null>(null)
const fallbackRequest = ref<SelectionSideChatRequest | null>(null)
const touchState: ContextMenuTouchState = { active: false, lastEndedAt: 0 }

function isEditableTarget(target: EventTarget | null) {
  return target instanceof HTMLElement && !!target.closest('input, textarea, [contenteditable="true"], select')
}

function onPointerDown(event: PointerEvent) {
  if (event.pointerType === 'touch') {
    touchState.active = true
  } else if (event.pointerType === 'mouse') {
    touchState.active = false
    touchState.lastEndedAt = 0
  }
}

function onTouchStart() {
  touchState.active = true
}

function finishTouch() {
  if (!touchState.active) return
  touchState.active = false
  touchState.lastEndedAt = Date.now()
}

function onPointerEnd(event: PointerEvent) {
  if (event.pointerType === 'touch') finishTouch()
}

function onContextMenu(event: MouseEvent) {
  if (mobile || deleteDisabled?.value || isEditableTarget(event.target)) return
  if (isTouchInitiatedContextMenu(event, touchState)) return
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
  touchState.active = false
  touchState.lastEndedAt = 0
  if (mobile || !el || typeof el.addEventListener !== 'function') return
  const capturePassive: AddEventListenerOptions = { capture: true, passive: true }
  el.addEventListener('pointerdown', onPointerDown, capturePassive)
  el.addEventListener('touchstart', onTouchStart, capturePassive)
  window.addEventListener('pointerup', onPointerEnd, capturePassive)
  window.addEventListener('pointercancel', onPointerEnd, capturePassive)
  window.addEventListener('touchend', finishTouch, capturePassive)
  window.addEventListener('touchcancel', finishTouch, capturePassive)
  el.addEventListener('contextmenu', onContextMenu)
  onCleanup(() => {
    touchState.active = false
    touchState.lastEndedAt = 0
    el.removeEventListener('pointerdown', onPointerDown, true)
    el.removeEventListener('touchstart', onTouchStart, true)
    window.removeEventListener('pointerup', onPointerEnd, true)
    window.removeEventListener('pointercancel', onPointerEnd, true)
    window.removeEventListener('touchend', finishTouch, true)
    window.removeEventListener('touchcancel', finishTouch, true)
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

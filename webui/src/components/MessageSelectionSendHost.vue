<script setup lang="ts">
import { defineAsyncComponent, inject, ref, watch } from 'vue'
import { appErrorMessage } from '../appErrorMessage'
import { copyText } from '../clipboard'
import { useGlobalState } from '../composables/useGlobalState'
import { mobileWorkspaceKey } from '../mobile/mobileWorkspaceContext'
import { memoryDeleteDisabled } from './memoryActionPolicy'
import MessageSelectionMenu from './MessageSelectionMenu.vue'
import {
  isMobileSelectionMenuEnvironment,
  isTouchInitiatedContextMenu,
  readSelectionFromContainer,
  SelectionSideChatOpenKey,
  type ContextMenuTouchState,
  type SelectionContextMenuTarget,
  type SelectionSideChatPayload,
  type SelectionSideChatRequest,
} from './selectionSend'

const SelectionSideChatPanel = defineAsyncComponent(() => import('./SelectionSideChatPanel.vue'))

const props = defineProps<{
  container: HTMLElement | null
  graphId?: string
  nodeId?: string
  allowEditable?: boolean
  resolveTarget?: (event: MouseEvent, container: HTMLElement) => SelectionContextMenuTarget | null
}>()

const mobile = inject(mobileWorkspaceKey, false)
const selectionMenuDisabled = mobile || isMobileSelectionMenuEnvironment()
const deleteDisabled = inject(memoryDeleteDisabled, null)
const openWorkspaceSideChat = inject(SelectionSideChatOpenKey, null)
const { lastError } = useGlobalState()

const menuState = ref<{ target: SelectionContextMenuTarget; anchor: { x: number; y: number } } | null>(null)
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
  if (selectionMenuDisabled || isMobileSelectionMenuEnvironment() || deleteDisabled?.value) return
  if (!props.allowEditable && isEditableTarget(event.target)) return
  if (isTouchInitiatedContextMenu(event, touchState)) return
  if (!props.container) return
  const resolved = props.resolveTarget
    ? props.resolveTarget(event, props.container)
    : (() => {
        const selectedText = readSelectionFromContainer(props.container)
        return selectedText ? { text: selectedText } : null
      })()
  if (!resolved?.text) return
  event.preventDefault()
  event.stopPropagation()
  menuState.value = {
    target: resolved,
    anchor: { x: event.clientX, y: event.clientY },
  }
}

function closeMenu() {
  menuState.value = null
}

function openSideChat() {
  const current = menuState.value
  menuState.value = null
  if (!current?.target.text) return
  const payload: SelectionSideChatPayload = {
    text: current.target.text,
    kind: current.target.kind,
    code: current.target.code,
    defaultPrompt: current.target.defaultPrompt,
    sourceGraphId: props.graphId,
    sourceNodeId: props.nodeId,
  }
  if (openWorkspaceSideChat) {
    openWorkspaceSideChat(payload)
    return
  }
  fallbackRequest.value = {
    ...payload,
    nonce: Date.now(),
  }
}

async function copySelectedText() {
  const current = menuState.value
  menuState.value = null
  const textToCopy = current?.target.copyText ?? current?.target.text
  if (!textToCopy) return
  try {
    await copyText(textToCopy)
  } catch (error) {
    lastError.value = appErrorMessage(error)
  }
}

watch(() => props.container, (el, _, onCleanup) => {
  menuState.value = null
  touchState.active = false
  touchState.lastEndedAt = 0
  if (selectionMenuDisabled || !el || typeof el.addEventListener !== 'function') return
  const capturePassive: AddEventListenerOptions = { capture: true, passive: true }
  window.addEventListener('pointerdown', onPointerDown, capturePassive)
  window.addEventListener('touchstart', onTouchStart, capturePassive)
  window.addEventListener('pointerup', onPointerEnd, capturePassive)
  window.addEventListener('pointercancel', onPointerEnd, capturePassive)
  window.addEventListener('touchend', finishTouch, capturePassive)
  window.addEventListener('touchcancel', finishTouch, capturePassive)
  el.addEventListener('contextmenu', onContextMenu)
  onCleanup(() => {
    touchState.active = false
    touchState.lastEndedAt = 0
    window.removeEventListener('pointerdown', onPointerDown, true)
    window.removeEventListener('touchstart', onTouchStart, true)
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
    v-if="!selectionMenuDisabled && menuState"
    :anchor="menuState.anchor"
    @close="closeMenu"
    @send-to-agent="openSideChat"
    @copy="copySelectedText"
  />
  <Teleport v-if="!selectionMenuDisabled && fallbackRequest" to="body">
    <SelectionSideChatPanel
      docked
      :request="fallbackRequest"
      @close="fallbackRequest = null"
    />
  </Teleport>
</template>

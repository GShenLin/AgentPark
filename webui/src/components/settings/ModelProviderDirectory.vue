<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import SelectionButton from '../SelectionButton.vue'

const props = defineProps<{
  entries: { id: string; summary: string }[]
  selectedId: string
  nativeEntries?: { id: string; label: string; summary: string }[]
  selectedNativeId?: string
}>()
const emit = defineEmits<{
  select: [id: string]
  'select-native': [id: string]
  add: [id: string]
  reorder: [ids: string[]]
}>()

const search = ref('')
const newId = ref('')
const query = computed(() => search.value.trim().toLowerCase())
const visibleNativeEntries = computed(() => (props.nativeEntries ?? []).filter(({ id, label, summary }) =>
  `${id} ${label} ${summary}`.toLowerCase().includes(query.value),
))
const visibleEntries = computed(() => props.entries.filter(({ id, summary }) =>
  `${id} ${summary}`.toLowerCase().includes(query.value),
))
const canReorder = computed(() => !query.value && props.entries.length > 1)
const addDisabled = computed(() => !newId.value.trim() || props.entries.some(
  ({ id }) => id === newId.value.trim(),
))
const list = ref<HTMLOListElement>()
const draggingId = ref('')
const dropTarget = ref<{ beforeId: string | null }>()
const announcement = ref('')
let pointer: { id: number; providerId: string; startY: number; x: number; y: number } | undefined
let scrollFrame = 0

function add() {
  if (addDisabled.value) return
  emit('add', newId.value.trim())
  newId.value = ''
  search.value = ''
}

function move(id: string, beforeId: string | null) {
  const ids = props.entries.map(entry => entry.id)
  const from = ids.indexOf(id)
  if (from < 0 || id === beforeId) return
  const reordered = ids.filter(value => value !== id)
  const to = beforeId === null ? reordered.length : reordered.indexOf(beforeId)
  if (to < 0 || to === from) return
  reordered.splice(to, 0, id)
  emit('reorder', reordered)
  announcement.value = t('provider.directoryMoved', { id, position: to + 1 })
}

function moveWithKeyboard(event: KeyboardEvent, id: string, index: number) {
  if (!canReorder.value || !['ArrowUp', 'ArrowDown'].includes(event.key)) return
  event.preventDefault()
  const next = index + (event.key === 'ArrowUp' ? -1 : 1)
  if (next < 0 || next >= props.entries.length) return
  const handle = event.currentTarget as HTMLButtonElement
  const before = event.key === 'ArrowUp' ? next : next + 1
  move(id, props.entries[before]?.id ?? null)
  void nextTick(() => handle.focus())
}

function startDrag(event: PointerEvent, id: string) {
  if (!canReorder.value || pointer || event.button !== 0) return
  const handle = event.currentTarget as HTMLButtonElement
  handle.setPointerCapture(event.pointerId)
  pointer = { id: event.pointerId, providerId: id, startY: event.clientY, x: event.clientX, y: event.clientY }
}

function updateDropTarget() {
  if (!list.value || !pointer) return 0
  const { x, y } = pointer
  const bounds = list.value.getBoundingClientRect()
  if (x < bounds.left || x > bounds.right || y < bounds.top || y > bounds.bottom) {
    dropTarget.value = undefined
    return 0
  }
  const before = Array.from(list.value.children).find(row => {
    const rect = row.getBoundingClientRect()
    return y < rect.top + rect.height / 2
  }) as HTMLElement | undefined
  dropTarget.value = { beforeId: before?.dataset.providerId ?? null }
  const edge = Math.min(36, bounds.height / 4)
  if (y < bounds.top + edge && list.value.scrollTop > 0) return -8
  if (y > bounds.bottom - edge && list.value.scrollTop + list.value.clientHeight < list.value.scrollHeight - 1) return 8
  return 0
}

function scrollWhileDragging() {
  scrollFrame = 0
  const distance = updateDropTarget()
  if (!distance || !list.value) return
  list.value.scrollTop += distance
  scrollFrame = requestAnimationFrame(scrollWhileDragging)
}

function trackDrag(event: PointerEvent) {
  if (!pointer || event.pointerId !== pointer.id) return
  pointer.x = event.clientX
  pointer.y = event.clientY
  if (!draggingId.value && Math.abs(pointer.y - pointer.startY) < 5) return
  draggingId.value = pointer.providerId
  if (!scrollFrame) scrollWhileDragging()
}

function cancelDrag() {
  cancelAnimationFrame(scrollFrame)
  scrollFrame = 0
  pointer = undefined
  draggingId.value = ''
  dropTarget.value = undefined
}

function finishDrag(event: PointerEvent) {
  if (pointer?.id !== event.pointerId) return
  if (draggingId.value) {
    pointer.x = event.clientX
    pointer.y = event.clientY
    updateDropTarget()
    if (dropTarget.value) move(pointer.providerId, dropTarget.value.beforeId)
  }
  cancelDrag()
}

watch(canReorder, value => { if (!value) cancelDrag() })
onBeforeUnmount(cancelDrag)
</script>

<template>
  <aside class="provider-directory settings-split__side" :aria-label="t('provider.directory')">
    <slot />
    <div class="directory-controls">
      <FormTextInput v-model="search" type="search" compact :placeholder="t('settings.searchProviders')" :aria-label="t('settings.searchProviders')" />
      <form class="directory-add" @submit.prevent="add">
        <FormTextInput v-model="newId" compact :placeholder="t('provider.newId')" :aria-label="t('provider.newId')" />
        <ActionButton compact type="submit" :disabled="addDisabled">{{ t('common.add') }}</ActionButton>
      </form>
    </div>
    <div class="provider-directory__scroll">
      <section v-if="visibleNativeEntries.length" class="directory-section" :aria-label="t('settingsDetail.nativeAccountsSection')">
        <h4 class="directory-section__title">{{ t('settingsDetail.nativeAccountsSection') }}</h4>
        <ol class="native-directory__items">
          <li
            v-for="item in visibleNativeEntries"
            :key="item.id"
            :data-native-account-id="item.id"
            class="native-directory-row"
          >
            <SelectionButton
              stacked
              :active="selectedNativeId === item.id"
              :title="item.summary || item.label"
              @click="emit('select-native', item.id)"
            >
              {{ item.label }}
              <template v-if="item.summary" #detail>{{ item.summary }}</template>
            </SelectionButton>
          </li>
        </ol>
      </section>

      <section class="directory-section" :aria-label="t('provider.directory')">
        <h4 v-if="(nativeEntries ?? []).length" class="directory-section__title">{{ t('provider.directory') }}</h4>
        <p v-if="entries.length > 1" class="directory-hint">
          {{ t(query ? 'provider.directoryClearSearch' : 'provider.directorySortHint') }}
        </p>
        <p v-if="!visibleEntries.length" class="directory-hint">
          {{ t(query ? 'provider.directoryNoResults' : 'provider.directoryEmpty') }}
        </p>
        <ol v-else ref="list" class="provider-directory__items settings-split__items">
          <li
            v-for="({ id, summary }, index) in visibleEntries"
            :key="id"
            :data-provider-id="id"
            class="directory-row"
            :class="{
              'is-dragging': draggingId === id,
              'drop-before': dropTarget?.beforeId === id,
              'drop-after': dropTarget?.beforeId === null && index === visibleEntries.length - 1,
            }"
          >
            <button
              type="button"
              class="drag-handle"
              :disabled="!canReorder"
              :aria-label="t('provider.directoryMove', { id })"
              :title="t('provider.directoryMove', { id })"
              aria-keyshortcuts="ArrowUp ArrowDown"
              @pointerdown="startDrag($event, id)"
              @pointermove="trackDrag"
              @pointerup="finishDrag"
              @pointercancel="cancelDrag"
              @lostpointercapture="cancelDrag"
              @keydown="moveWithKeyboard($event, id, index)"
            >
              <span class="drag-dots" aria-hidden="true"></span>
            </button>
            <SelectionButton stacked :active="!selectedNativeId && selectedId === id" :title="summary || id" @click="emit('select', id)">
              {{ id }}
              <template v-if="summary" #detail>{{ summary }}</template>
            </SelectionButton>
          </li>
        </ol>
      </section>
    </div>
    <span class="directory-announcement" role="status">{{ announcement }}</span>
  </aside>
</template>

<style scoped>
.provider-directory { gap: 8px; overflow: hidden; }
.directory-controls { display: grid; gap: 6px; }
.directory-add { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 6px; }
.directory-add input { min-width: 0; }
.directory-hint { margin: 0; color: var(--settings-muted, var(--text-secondary)); }
.provider-directory__scroll {
  display: flex;
  flex-direction: column;
  flex: 1 1 auto;
  min-height: 0;
  gap: 10px;
  padding-inline-end: 4px;
  overflow-y: auto;
  overscroll-behavior-y: contain;
}
.directory-section {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.directory-section__title {
  margin: 0;
  padding: 2px 2px 0;
  color: var(--settings-muted, var(--text-secondary));
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.02em;
}
.native-directory__items {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin: 0;
  padding: 0;
  list-style: none;
}
.native-directory-row .selection-button {
  width: 100%;
  min-width: 0;
  --ui-selection-stacked-height: 42px;
}
.provider-directory .provider-directory__items {
  flex: 0 0 auto;
  gap: 5px;
  margin: 0;
  padding: 2px 0;
  overflow: visible;
  list-style: none;
}
.directory-row {
  position: relative;
  display: grid;
  flex: 0 0 auto;
  grid-template-columns: 26px minmax(0, 1fr);
  gap: 3px;
}
.directory-row .selection-button { min-width: 0; --ui-selection-stacked-height: 42px; }
.directory-row.is-dragging { opacity: 0.55; }
.directory-row.drop-before::before,
.directory-row.drop-after::after {
  position: absolute;
  z-index: 1;
  inset-inline: 3px;
  height: 2px;
  border-radius: 2px;
  background: var(--ui-control-focus, var(--text-accent));
  pointer-events: none;
  content: '';
}
.directory-row.drop-before::before { top: -3px; }
.directory-row.drop-after::after { bottom: -3px; }
.drag-handle {
  display: grid;
  place-items: center;
  align-self: stretch;
  padding: 0;
  border: 0;
  border-radius: 5px;
  color: var(--text-secondary);
  background: transparent;
  cursor: grab;
  touch-action: none;
}
.drag-handle:active { cursor: grabbing; }
.drag-handle:disabled { opacity: 0.35; cursor: default; touch-action: auto; }
.drag-handle:hover:not(:disabled) { background: var(--bg-hover); }
.drag-handle:focus-visible { outline: 2px solid var(--ui-control-focus, var(--text-accent)); outline-offset: -2px; }
.drag-dots {
  width: 10px;
  height: 15px;
  background: radial-gradient(circle, currentColor 1px, transparent 1.5px) 0 0 / 5px 5px;
}
.directory-announcement {
  position: absolute;
  width: 1px;
  height: 1px;
  overflow: hidden;
  clip-path: inset(50%);
}
</style>

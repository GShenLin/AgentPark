<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import type { NodeSession } from '../nodeSessionsApi'
import NodeSessionListItem from './NodeSessionListItem.vue'
import FormTextInput from './FormTextInput.vue'

const props = defineProps<{
  rows: NodeSession[]; selectedId: string; disabled: boolean; canRename?: boolean; readOnly?: boolean
  editor?: { id: string; title: string } | null
}>()
const emit = defineEmits<{
  select: [id: string]
  move: [id: string, anchor: string, position: 'before' | 'after']
  rename: [id: string]; editTitle: [title: string]; saveTitle: []; cancelRename: []
  contextmenu: [event: MouseEvent, session: NodeSession]
}>()
const renameInputs = ref<InstanceType<typeof FormTextInput>[]>([])
watch(() => props.editor?.id, async (id) => {
  if (!id || !props.rows.some(row => row.id === id)) return
  await nextTick()
  if (props.editor?.id !== id) return
  renameInputs.value[0]?.focus()
  renameInputs.value[0]?.select()
})
const dragging = ref('')
const marker = ref<{ id: string; position: 'before' | 'after' }>()
function reset() { dragging.value = ''; marker.value = undefined }
function start(event: DragEvent, id: string) {
  if (!event.dataTransfer || props.disabled || props.readOnly) return
  dragging.value = id
  event.dataTransfer.effectAllowed = 'move'
  event.dataTransfer.setData('application/x-agentpark-session', id)
}
function over(event: DragEvent, id: string) {
  if (!dragging.value || dragging.value === id || props.disabled) { marker.value = undefined; return }
  event.preventDefault()
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect()
  marker.value = { id, position: event.clientY < rect.top + rect.height / 2 ? 'before' : 'after' }
}
function drop(event: DragEvent, id: string) {
  over(event, id)
  if (marker.value) emit('move', dragging.value, id, marker.value.position)
  reset()
}
function leave(event: DragEvent) {
  const list = event.currentTarget as HTMLElement
  if (!(event.relatedTarget instanceof Node) || !list.contains(event.relatedTarget)) marker.value = undefined
}
function step(index: number, direction: -1 | 1) {
  const anchor = props.rows[index + direction]
  if (anchor && !props.disabled && !props.readOnly) emit('move', props.rows[index]!.id, anchor.id, direction < 0 ? 'before' : 'after')
}
</script>

<template>
  <ul class="session-rows" @dragleave="leave">
    <template v-for="(row, index) in rows" :key="row.id">
      <li v-if="editor?.id === row.id" class="session-row-editor">
        <form @submit.prevent="emit('saveTitle')">
          <FormTextInput ref="renameInputs" compact aria-label="会话名称" maxlength="120" required :readonly="disabled"
            :model-value="editor.title" @update:model-value="emit('editTitle', $event)"
            @blur="emit('saveTitle')" @keydown.esc.stop.prevent="emit('cancelRename')" />
        </form>
      </li>
      <NodeSessionListItem v-else :session="row" :selected="row.id === selectedId" :renamable="canRename && !disabled"
        :draggable="!readOnly && !disabled && rows.length > 1" :class="marker?.id === row.id ? marker.position : undefined"
        @select="emit('select', row.id)" @rename="emit('rename', row.id)"
        @contextmenu="emit('contextmenu', $event, row)"
        @dragstart="start($event, row.id)" @dragover="over($event, row.id)" @drop.stop="drop($event, row.id)" @dragend="reset"
        @keydown.alt.up.prevent="step(index, -1)" @keydown.alt.down.prevent="step(index, 1)" />
    </template>
  </ul>
</template>

<style scoped>
.session-rows { list-style: none; padding: 0; margin: 0; }
.session-rows li + li { margin-top: 3px; }
.session-rows .before { box-shadow: 0 -2px var(--text-accent, #4269c7); }
.session-rows .after { box-shadow: 0 2px var(--text-accent, #4269c7); }
.session-row-editor { display: grid; align-items: center; min-height: 38px; padding: 3px 2px; }
</style>

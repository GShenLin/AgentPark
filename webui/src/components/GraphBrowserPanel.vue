<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'
import { type GraphInfo, type GraphProfile } from '../api'
import WebFolderPickerDialog from './WebFolderPickerDialog.vue'
import ActionButton from './ActionButton.vue'
import DangerButton from './DangerButton.vue'
import FormSelect from './FormSelect.vue'
import FormTextInput from './FormTextInput.vue'
import GraphContents from './graph-browser/GraphContents.vue'
import KnowledgeScopeEditor from './KnowledgeScopeEditor.vue'
import { useGlobalState } from '../composables/useGlobalState'
import { t } from '../i18n'
import { canDeleteProject } from '../projectDeletion'

const props = defineProps<{
  graphId: string; graphNameInput: string; graphWorkingPathInput: string
  graphLoading: boolean; graphCreating: boolean; graphMemoryClearingId: string
  graphs: GraphInfo[]; graphProfiles: GraphProfile[]; selectedGraphProfileId: string
}>()
const emit = defineEmits<{
  'update:graphNameInput': [value: string]
  'update:graphWorkingPathInput': [value: string]
  'update:selectedGraphProfileId': [value: string]
  graphPathError: [message: string]
  newGraph: []
  saveGraphConfig: []; saveGraphProfile: []; createGraphFromProfile: []; deleteGraphProfile: []; refreshGraphs: []
  loadGraphConfig: [graph: GraphInfo]; clearGraphMemory: [graph: GraphInfo]
  deleteGraphConfig: [graph: GraphInfo]; toggleGraphVisibility: [graph: GraphInfo]
  navigateGraphNode: [payload: { graph: GraphInfo; nodeId: string }]
  navigateGraphGroup: [payload: { graph: GraphInfo; groupId: string }]
}>()
const { nodeGraphDrag, nodeGraphDropTargetId, nodeGraphMoveInProgress } = useGlobalState()
const expandedGraphId = ref(props.graphId)
const folderPickerOpen = ref(false)
watch(() => props.graphId, id => { expandedGraphId.value = id })
function toggle(graph: GraphInfo) { expandedGraphId.value = expandedGraphId.value === graph.id ? '' : graph.id }

function onGraphInfoClick(graph: GraphInfo) {
  toggle(graph)
}

function onGraphInfoKeydown(graph: GraphInfo, event: KeyboardEvent) {
  if (event.key !== 'Enter' && event.key !== ' ') return
  event.preventDefault()
  toggle(graph)
}

function updateGraphName(value: string) {
  emit('update:graphNameInput', value)
}

function canReceiveDraggedNode(graph: GraphInfo) {
  return !!nodeGraphDrag.value?.moved
    && !nodeGraphMoveInProgress.value
    && graph.id !== nodeGraphDrag.value.sourceGraphId
}

function onGraphDropPointerEnter(graph: GraphInfo) {
  if (canReceiveDraggedNode(graph)) nodeGraphDropTargetId.value = graph.id
}

function onGraphDropPointerLeave(graph: GraphInfo) {
  if (nodeGraphDropTargetId.value === graph.id) nodeGraphDropTargetId.value = ''
}

function updateGraphWorkingPath(value: string) {
  emit('update:graphWorkingPathInput', value)
}

async function selectGraphWorkingPath(path: string) {
  folderPickerOpen.value = false
  emit('update:graphWorkingPathInput', path)
  await nextTick()
  emit('saveGraphConfig')
}

function updateSelectedGraphProfile(value: string) {
  emit('update:selectedGraphProfileId', value)
}

</script>

<template>
    <div class="graph-panel">
      <details class="graph-project-details">
        <summary class="graph-section-heading">
          <strong>{{ t('memory.currentGraph') }}</strong><span>{{ graphNameInput || graphId }}</span>
        </summary>
        <div class="graph-project-controls">
          <label class="graph-project-field">
            <FormTextInput
              class="graph-input"
              :aria-label="t('memory.graphName')"
              :placeholder="t('memory.graphName')"
              :model-value="graphNameInput"
              @update:model-value="updateGraphName"
            />
          </label>
          <div class="graph-actions">
            <ActionButton variant="primary" compact @click="emit('saveGraphConfig')">{{ t('common.save') }}</ActionButton>
            <ActionButton compact :disabled="graphCreating" @click="emit('newGraph')">{{ t('nodeUi.newGraph') }}</ActionButton>
            <ActionButton compact @click="emit('saveGraphProfile')">{{ t('memory.saveProfile') }}</ActionButton>
            <ActionButton compact @click="emit('refreshGraphs')">{{ t('common.refresh') }}</ActionButton>
          </div>
          <div class="graph-project-field">
            <div class="graph-path-row">
              <FormTextInput id="graph-project-working-path"
                class="graph-input graph-path-input"
                :aria-label="t('memory.graphWorkingPath')"
                :placeholder="t('memory.graphWorkingPath')"
                :model-value="graphWorkingPathInput"
                @update:model-value="updateGraphWorkingPath"
                @blur="emit('saveGraphConfig')"
              />
              <ActionButton compact @click="folderPickerOpen = true">{{ t('memory.changeFolder') }}</ActionButton>
            </div>
          </div>
          <KnowledgeScopeEditor :scope="{ graphId }" :disabled="graphLoading || graphCreating" />
          <div class="graph-actions">
            <FormSelect
              class="graph-input profile-input"
              :aria-label="t('memory.profile')"
              :model-value="selectedGraphProfileId"
              @change="updateSelectedGraphProfile"
            >
              <option value="">{{ t('memory.profile') }}</option>
              <option v-for="profile in graphProfiles" :key="profile.id" :value="profile.id">
                {{ profile.name || profile.id }}
              </option>
            </FormSelect>
            <ActionButton
              variant="primary"
              compact
              :disabled="!selectedGraphProfileId"
              @click="emit('createGraphFromProfile')"
            >
              {{ t('nodeUi.createFromProfile') }}
            </ActionButton>
            <DangerButton
              compact
              :disabled="!selectedGraphProfileId"
              @click="emit('deleteGraphProfile')"
            >
              {{ t('nodeUi.deleteProfileAction') }}
            </DangerButton>
          </div>
        </div>
      </details>
      <div class="graph-section-heading"><strong>{{ t('memory.graphs') }}</strong><span>{{ graphs.length }}</span></div>
      <p class="graph-hierarchy-hint">{{ t('memory.graphHierarchyHint') }}</p>
      <div class="graph-list">
        <div v-if="graphLoading" class="graph-empty">{{ t('memory.loadingGraphs') }}</div>
        <div v-else-if="graphs.length === 0" class="graph-empty">{{ t('memory.noGraphs') }}</div>
        <div v-else class="graph-items">
          <div
            v-for="graph in graphs"
            :key="graph.id"
            class="graph-item-shell"
            :class="{
              'graph-current': graph.id === graphId,
              'node-drop-available': canReceiveDraggedNode(graph),
              'node-drop-target': nodeGraphDropTargetId === graph.id,
            }"
            @pointerenter="onGraphDropPointerEnter(graph)"
            @pointerleave="onGraphDropPointerLeave(graph)"
          >
            <div class="graph-item">
              <div
                class="graph-info graph-info-clickable"
                tabindex="0"
                role="button"
                :aria-expanded="expandedGraphId === graph.id"
                @click="onGraphInfoClick(graph)"
                @keydown="onGraphInfoKeydown(graph, $event)"
              >
                <div class="graph-name-row">
                  <span class="graph-expander">{{ expandedGraphId === graph.id ? '-' : '+' }}</span>
                  <span class="graph-kind">{{ t('nodeUi.graph') }}</span><div class="graph-name">{{ graph.name }}</div><span v-if="graph.id === graphId" class="graph-current-label">{{ t('memory.current') }}</span>
                </div>
                <div class="graph-meta">{{ graph.updated_at || graph.id }}</div>
                <div v-if="nodeGraphDropTargetId === graph.id" class="graph-node-drop-hint">
                  {{ t('memory.dropNodeToMove') }}
                </div>
              </div>
              <div class="graph-item-actions">
                <ActionButton
                  v-if="graph.visibility_editable"
                  compact
                  @click="emit('toggleGraphVisibility', graph)"
                >
                  {{ graph.private ? t('nodeUi.makePublic') : t('nodeUi.makePrivate') }}
                </ActionButton>
                <ActionButton compact @click="emit('loadGraphConfig', graph)">{{ t('memory.load') }}</ActionButton>
                <DangerButton
                  compact
                  :disabled="graphMemoryClearingId === graph.id"
                  @click="emit('clearGraphMemory', graph)"
                >
                  {{ graphMemoryClearingId === graph.id ? t('nodeUi.clearing') : t('nodeUi.clearMemory') }}
                </DangerButton>
                <DangerButton v-if="canDeleteProject(graph)" compact @click="emit('deleteGraphConfig', graph)">{{ t('common.delete') }}</DangerButton>
              </div>
            </div>
            <GraphContents v-if="expandedGraphId === graph.id" :key="graph.id" :graph="graph"
              :refresh-key="graphs" @navigate-node="emit('navigateGraphNode', { graph, nodeId: $event })"
              @open-group="emit('navigateGraphGroup', { graph, groupId: $event })" />
          </div>
        </div>
      </div>
    </div>

  <WebFolderPickerDialog :open="folderPickerOpen" :initial-path="graphWorkingPathInput" :title="t('memory.changeFolder')"
    @close="folderPickerOpen = false" @select="selectGraphWorkingPath" @error="emit('graphPathError', $event)" />
</template>

<style scoped src="./graph-browser/graphBrowser.css"></style>

<script setup lang="ts">
import { computed, inject, ref, type ComponentPublicInstance } from 'vue'
import { AgentBoardKey } from './context'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import CanvasContextMenu from './CanvasContextMenu.vue'
import NodeContextMenu from './NodeContextMenu.vue'
import NodeCardItem from './NodeCardItem.vue'
import NodeOutputRoutesPanel from './NodeOutputRoutesPanel.vue'
import GroupFrames from '../../groups/GroupFrames.vue'
import { useDesktopNodeCreation, type NodeCreationMenu } from './useDesktopNodeCreation'

const injected = inject(AgentBoardKey, null)
if (!injected) {
  throw new Error('AgentBoard context not found')
}
const ctx = injected

const { board: boardEl, canvas: canvasEl, scale, surface, panning, fit, zoomTo, pointAt, onWheel } = ctx.viewport
const contextMenuRef = ref<NodeCreationMenu | null>(null)
const nodeContextMenuRef = ref<{
  openAt: (screenPoint: { x: number; y: number }, nodeId: string) => void
  closeMenu: () => void
} | null>(null)

const items = computed(() => ctx.nodes.value)
const surfaceStyle = computed(() => ({
  width: surface.value.overflowWidth === null ? '100%' : `${surface.value.overflowWidth}px`,
  height: surface.value.overflowHeight === null ? '100%' : `${surface.value.overflowHeight}px`,
  backgroundPosition: `${surface.value.origin.x}px ${surface.value.origin.y}px`,
  '--board-grid-cell-width': `${ctx.gridSettings.value.cellWidth * scale.value}px`,
  '--board-grid-cell-height': `${ctx.gridSettings.value.cellHeight * scale.value}px`,
}))
const contentStyle = computed(() => ({
  left: `${surface.value.origin.x}px`,
  top: `${surface.value.origin.y}px`,
  transform: `scale(${scale.value})`,
}))
const nodesWithOutputRoutes = computed(() => {
  const sourceIds = new Set(ctx.links.value.map((link) => link.from.node))
  return ctx.nodes.value.filter((node) => sourceIds.has(node.id))
})

function getBoardPoint(event: { clientX: number; clientY: number }) {
  return pointAt(event.clientX, event.clientY)
}

function bindCanvas(element: Element | ComponentPublicInstance | null) {
  canvasEl.value = element instanceof HTMLElement ? element : null
}

useDesktopNodeCreation({
  ready: () => ctx.availableNodes.value.length > 0,
  board: boardEl,
  menu: contextMenuRef,
  toBoard: point => pointAt(point.x, point.y),
})

function onBoardContextMenu(event: MouseEvent) {
  const target = event.target as HTMLElement | null
  const nodeEl = target?.closest('.node-card') as HTMLElement | null
  event.preventDefault()
  if (nodeEl) {
    const nodeId = String(nodeEl.dataset.boardItemId || '').trim()
    if (nodeId) {
      nodeContextMenuRef.value?.openAt({ x: event.clientX, y: event.clientY }, nodeId)
    }
    return
  }
  contextMenuRef.value?.openAt(getBoardPoint(event), ctx.currentGraphId.value)
}

</script>

<template>
  <div class="board-workspace">
    <div class="board-view-controls" role="group" :aria-label="t('workspace.boardViewControls')">
      <ActionButton compact @click="fit()">{{ t('workspace.boardFit') }}</ActionButton>
      <div class="board-zoom-controls">
        <ActionButton compact icon :title="t('workspace.boardZoomOut')" :aria-label="t('workspace.boardZoomOut')"
          @click="zoomTo(scale / 1.2)">−</ActionButton>
        <ActionButton compact :title="t('workspace.boardZoomReset')"
          :aria-label="`${Math.round(scale * 100)}% · ${t('workspace.boardZoomReset')}`"
          @click="zoomTo(1)">{{ Math.round(scale * 100) }}%</ActionButton>
        <ActionButton compact icon :title="t('workspace.boardZoomIn')" :aria-label="t('workspace.boardZoomIn')"
          @click="zoomTo(scale * 1.2)">+</ActionButton>
      </div>
    </div>
    <div
      ref="boardEl"
      class="agent-board"
      :class="{ panning }"
      @pointermove="ctx.onBoardPointerMove"
      @pointerleave="ctx.onBoardPointerLeave"
      @mousedown.capture="ctx.onBoardMouseDownCapture"
      @wheel.capture="onWheel"
      @dragover="ctx.onBoardDragOver"
      @drop="ctx.onBoardDrop"
      @contextmenu="onBoardContextMenu"
    >
      <div class="agent-canvas" :style="surfaceStyle">
        <div :ref="bindCanvas" class="canvas-content" :style="contentStyle">
          <GroupFrames :state="ctx.groups" :grid="ctx.gridSettings.value" :point="getBoardPoint" />
          <div
            v-if="ctx.selectionRect.value"
            class="selection-rect"
            :style="{
              left: `${ctx.selectionRect.value.x}px`,
              top: `${ctx.selectionRect.value.y}px`,
              width: `${ctx.selectionRect.value.width}px`,
              height: `${ctx.selectionRect.value.height}px`,
            }"
          ></div>

          <NodeCardItem
            v-for="node in items"
            :key="`node:${node.id}`"
            :node="node"
          />
          <NodeOutputRoutesPanel
            v-for="node in nodesWithOutputRoutes"
            :key="JSON.stringify([ctx.currentGraphId.value, node.id])"
            :node="node"
          />
        </div>
      </div>
      <CanvasContextMenu ref="contextMenuRef" />
      <NodeContextMenu
        ref="nodeContextMenuRef"
        @open-settings="ctx.openNodeSettings"
        @start-group-chat="(graphId, nodeId) => ctx.startGroupChat?.(graphId, nodeId)"
      />
    </div>
  </div>
</template>

<style scoped>
.board-workspace { flex: 1; min-width: 0; min-height: 0; display: flex; flex-direction: column; }
.board-view-controls {
  display: flex; flex: none; align-items: center; gap: 8px; padding: 6px 12px;
  background: var(--bg-primary); border-bottom: 1px solid var(--border-subtle);
  --ui-control-height-compact: 30px;
}
.board-zoom-controls { display: flex; gap: 2px; align-items: center; font-variant-numeric: tabular-nums; }
.board-zoom-controls > button:nth-child(2) { min-width: 54px; }
.agent-board {
  flex: 1;
  min-height: 0;
  overflow: auto;
  overflow-anchor: none;
  overscroll-behavior: contain;
  scrollbar-width: thin;
  background-color: var(--theme-panel-board-canvas-background-color, transparent);
  background-image: var(--theme-panel-board-canvas-background-image, none);
  background-size: var(--theme-panel-board-canvas-background-size, cover);
  background-position: var(--theme-panel-board-canvas-background-position, center);
  background-repeat: var(--theme-panel-board-canvas-background-repeat, no-repeat);
  background-blend-mode: var(--theme-panel-board-canvas-background-blend-mode, normal);
}

.agent-board.panning {
  cursor: grabbing;
}

.agent-canvas {
  position: relative;
  min-width: 100%;
  min-height: 100%;
  overflow: clip;
  background-image:
    linear-gradient(to right, rgba(148, 163, 184, 0.1) 1px, transparent 1px),
    linear-gradient(to bottom, rgba(148, 163, 184, 0.1) 1px, transparent 1px);
  background-size: var(--board-grid-cell-width) var(--board-grid-cell-height);
}
.canvas-content { position: absolute; width: 0; height: 0; transform-origin: left top; }

.selection-rect {
  position: absolute;
  border: 1px dashed rgba(125, 211, 252, 0.95);
  background: rgba(56, 189, 248, 0.16);
  pointer-events: none;
}

</style>

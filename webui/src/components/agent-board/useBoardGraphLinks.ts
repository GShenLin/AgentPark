import type { Ref } from 'vue'
import { boardLinkExists, createBoardLink, createBoardLinkSession, createBoardLinkTarget } from './boardLinks'
import type { BoardGridSettings } from './boardGrid'
import { buildLinkPath, getNodePortPosition, normalizePortCount, pruneLinksForNodePorts } from './boardModel'
import { nodeCardHeight, nodeCardWidth } from './boardModel'
import type { LinkItem, LinkSession, NodeCard } from './context'

const PORT_RADIUS = 6

export function useBoardGraphLinks(options: {
  nodes: Ref<NodeCard[]>
  links: Ref<LinkItem[]>
  linkSession: Ref<LinkSession | null>
  gridSettings: Ref<BoardGridSettings>
  lastError: Ref<string | null>
  getCanvasPoint: (event: PointerEvent) => { x: number; y: number }
  syncGraphSnapshot: () => void
  persistGraphConfig: (reason: string) => Promise<void>
}) {
  const {
    nodes,
    links,
    linkSession,
    gridSettings,
    lastError,
    getCanvasPoint,
    syncGraphSnapshot,
    persistGraphConfig,
  } = options

  function getPortPosition(id: string, side: 'input' | 'output', portIndex = 0) {
    const node = nodes.value.find((n) => n.id === id)
    return getNodePortPosition({
      node,
      side,
      portIndex,
      cardWidth: nodeCardWidth(node),
      cardHeight: nodeCardHeight(node),
      portRadius: PORT_RADIUS,
      grid: gridSettings.value,
    })
  }

  function pruneInvalidLinksForNode(nodeId: string) {
    const node = nodes.value.find((item) => item.id === nodeId)
    if (!node) return false
    const before = links.value.length
    links.value = pruneLinksForNodePorts({
      links: links.value,
      nodeId,
      inputNum: node.inputNum,
      outputNum: node.outputNum,
    })
    return links.value.length !== before
  }

  function detachLinks(id: string) {
    const before = links.value.length
    links.value = links.value.filter((link) => !(link.from.node === id || link.to.node === id))
    if (links.value.length !== before) {
      syncGraphSnapshot()
      void persistGraphConfig('detach_links')
    }
  }

  function onLinkPointerMove(event: PointerEvent) {
    const session = linkSession.value
    if (!session || event.pointerId !== session.pointerId) return
    const { x, y } = getCanvasPoint(event)
    session.currentX = x
    session.currentY = y
  }

  function clearLinkSession(event?: Event) {
    if (!linkSession.value) return
    linkSession.value = null
    stopLinkListeners()
    if (event && event.cancelable) event.preventDefault()
  }

  function onLinkPointerUp(event: Event) {
    clearLinkSession(event)
  }

  function stopLinkListeners() {
    window.removeEventListener('pointermove', onLinkPointerMove)
    window.removeEventListener('pointerup', onLinkPointerUp)
    window.removeEventListener('blur', onLinkPointerUp)
  }

  function startLink(id: string, outputIndex: number, event: PointerEvent) {
    if (event.button !== 0) return
    const pos = getPortPosition(id, 'output', outputIndex)
    if (!pos) return
    linkSession.value = createBoardLinkSession({
      nodeId: id,
      outputIndex,
      pointerId: event.pointerId,
      position: pos,
    })
    window.addEventListener('pointermove', onLinkPointerMove)
    window.addEventListener('pointerup', onLinkPointerUp)
    window.addEventListener('blur', onLinkPointerUp)
    event.preventDefault()
    event.stopPropagation()
  }

  function completeLink(targetId: string, inputIndex: number, event: PointerEvent) {
    const session = linkSession.value
    if (!session) return
    if (session.from.node === targetId) {
      clearLinkSession(event)
      return
    }
    const targetEndpoint = createBoardLinkTarget(targetId, inputIndex)
    if (boardLinkExists(links.value, session.from, targetEndpoint)) {
      clearLinkSession(event)
      return
    }
    links.value.push(createBoardLink(session.from, targetEndpoint))
    syncGraphSnapshot()
    void persistGraphConfig('complete_link')
    clearLinkSession(event)
  }

  async function addOutputRoute(sourceId: string) {
    const sourceNode = nodes.value.find((node) => node.id === sourceId)
    if (!sourceNode) return
    const targetNodes = nodes.value.filter((node) => node.id !== sourceId)
    if (!targetNodes.length) {
      lastError.value = 'Create another node before adding an output route.'
      return
    }

    const outputCount = normalizePortCount(sourceNode.outputNum, 1)
    for (let outputIndex = 0; outputIndex < outputCount; outputIndex += 1) {
      const from = { node: sourceId, index: outputIndex }
      for (const targetNode of targetNodes) {
        const inputCount = normalizePortCount(targetNode.inputNum, 1)
        for (let inputIndex = 0; inputIndex < inputCount; inputIndex += 1) {
          const to = { node: targetNode.id, index: inputIndex }
          if (boardLinkExists(links.value, from, to)) continue
          links.value.push(createBoardLink(from, to))
          syncGraphSnapshot()
          await persistGraphConfig('add_output_route')
          return
        }
      }
    }

    lastError.value = 'All available output routes already exist.'
  }

  async function updateOutputRoute(
    routeId: string,
    patch: { outputIndex?: number; targetNodeId?: string; inputIndex?: number },
  ) {
    const index = links.value.findIndex((link) => link.id === routeId)
    const existing = links.value[index]
    if (index < 0 || !existing) return
    const next = {
      ...existing,
      from: {
        ...existing.from,
        index: patch.outputIndex == null ? existing.from.index : Math.max(0, Math.floor(Number(patch.outputIndex) || 0)),
      },
      to: {
        node: patch.targetNodeId == null ? existing.to.node : String(patch.targetNodeId || '').trim(),
        index: patch.inputIndex == null ? existing.to.index : Math.max(0, Math.floor(Number(patch.inputIndex) || 0)),
      },
    }
    if (!next.to.node || next.to.node === next.from.node) return
    const duplicate = links.value.some(
      (link) =>
        link.id !== routeId &&
        link.from.node === next.from.node &&
        link.from.index === next.from.index &&
        link.to.node === next.to.node &&
        link.to.index === next.to.index,
    )
    if (duplicate) return
    links.value.splice(index, 1, next)
    syncGraphSnapshot()
    await persistGraphConfig('update_output_route')
  }

  async function removeOutputRoute(routeId: string) {
    const before = links.value.length
    links.value = links.value.filter((link) => link.id !== routeId)
    if (links.value.length === before) return
    syncGraphSnapshot()
    await persistGraphConfig('remove_output_route')
  }

  function linkPath(link: LinkItem) {
    const start = getPortPosition(link.from.node, 'output', link.from.index)
    const end = getPortPosition(link.to.node, 'input', link.to.index)
    if (!start || !end) return ''
    return buildLinkPath(start, end)
  }

  function activeLinkPath() {
    const session = linkSession.value
    if (!session) return ''
    return buildLinkPath({ x: session.startX, y: session.startY }, { x: session.currentX, y: session.currentY })
  }

  return {
    pruneInvalidLinksForNode,
    detachLinks,
    startLink,
    completeLink,
    linkPath,
    activeLinkPath,
    addOutputRoute,
    updateOutputRoute,
    removeOutputRoute,
    stopLinkListeners,
  }
}

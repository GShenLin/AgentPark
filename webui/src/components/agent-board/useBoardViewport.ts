import { computed, nextTick, onBeforeUnmount, reactive, ref, watch, type Ref } from 'vue'
import type { GroupBounds } from '../../groups/groupApi'
import type { BoardGridSettings } from './boardGrid'
import { enclosingBoardRect, fitBoardScale, getBoardSurface, nodeCardBounds, type BoardRect, type BoardSize } from './boardLayout'
import type { NodeCard } from './context'

type Point = { x: number; y: number }

function measureViewport(board: HTMLElement, size: BoardSize = { width: board.clientWidth, height: board.clientHeight }): BoardRect {
  const rect = board.getBoundingClientRect()
  const edges = { left: rect.left, top: rect.top, right: rect.left + size.width, bottom: rect.top + size.height }
  const overlays = (board.closest('.content') || document).querySelectorAll<HTMLElement>('[data-board-occlusion]')
  for (const overlay of overlays) {
    const box = overlay.getBoundingClientRect()
    if (box.right <= rect.left || box.left >= rect.right || box.bottom <= rect.top || box.top >= rect.bottom) continue
    switch (overlay.dataset.boardOcclusion) {
      case 'left': edges.left = Math.max(edges.left, box.right); break
      case 'right': edges.right = Math.min(edges.right, box.left); break
      case 'top': edges.top = Math.max(edges.top, box.bottom); break
      case 'bottom': edges.bottom = Math.min(edges.bottom, box.top); break
    }
  }
  return { x: edges.left, y: edges.top, width: Math.max(1, edges.right - edges.left), height: Math.max(1, edges.bottom - edges.top) }
}

function center(rect: BoardRect): Point {
  return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 }
}

export function useBoardViewport(options: {
  board: Ref<HTMLElement | null>
  nodes: Ref<NodeCard[]>
  grid: Ref<BoardGridSettings>
  groupBounds: () => GroupBounds[]
}) {
  const { board } = options
  const canvas = ref<HTMLElement | null>(null)
  const scale = ref(1)
  const viewportSize = ref({ width: 0, height: 0 })
  const viewportFrameSize = ref({ width: 0, height: 0 })
  const initialFitRequested = ref(false)
  const viewReference = ref<BoardRect | null>(null)
  const routeBounds = reactive(new Map<string, BoardRect>())
  const nodes = computed(() => options.nodes.value.map(node => nodeCardBounds(node, options.grid.value)))
  const items = computed(() => [...nodes.value, ...options.groupBounds()])
  const content = computed(() => enclosingBoardRect(items.value))
  const visibleContent = computed(() => enclosingBoardRect([...items.value, ...routeBounds.values()]))
  const surface = computed(() => getBoardSurface(visibleContent.value, viewportSize.value, scale.value, viewReference.value))
  const panning = ref(false)
  let gesture = 0
  let graphOpenedAtGesture = 0
  let fittingViewport = false
  let panStart: { board: HTMLElement; x: number; y: number; left: number; top: number } | null = null

  function setRouteBounds(id: string, bounds: BoardRect | null) {
    if (bounds) routeBounds.set(id, bounds)
    else routeBounds.delete(id)
  }

  watch(board, (element, _, onCleanup) => {
    if (!element) return
    const measure = () => {
      const width = element.clientWidth
      const height = element.clientHeight
      if (width !== viewportSize.value.width || height !== viewportSize.value.height) viewportSize.value = { width, height }
      const frameWidth = element.offsetWidth
      const frameHeight = element.offsetHeight
      if (frameWidth !== viewportFrameSize.value.width || frameHeight !== viewportFrameSize.value.height) {
        viewportFrameSize.value = { width: frameWidth, height: frameHeight }
      }
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    onCleanup(() => observer.disconnect())
  }, { flush: 'post' })

  function cancelScroll() {
    gesture += 1
    initialFitRequested.value = false
  }

  function resetForGraph() {
    endPan()
    cancelScroll()
    graphOpenedAtGesture = gesture
    fittingViewport = false
    viewReference.value = null
    scale.value = 1
    board.value?.scrollTo({ left: 0, top: 0 })
  }

  function pointAt(clientX: number, clientY: number): Point {
    const rect = canvas.value?.getBoundingClientRect()
    if (!rect) return { x: 0, y: 0 }
    return { x: (clientX - rect.left) / scale.value, y: (clientY - rect.top) / scale.value }
  }

  async function setView(element: HTMLElement, point: Point, anchor: Point, nextScale: number) {
    cancelScroll()
    const version = gesture
    scale.value = nextScale
    await nextTick()
    const rect = canvas.value?.getBoundingClientRect()
    if (!rect || version !== gesture || board.value !== element) return false
    element.scrollTo({
      left: element.scrollLeft + rect.left + point.x * nextScale - anchor.x,
      top: element.scrollTop + rect.top + point.y * nextScale - anchor.y,
    })
    return true
  }

  async function fit() {
    const element = board.value
    if (!element?.offsetWidth || !element.offsetHeight) return false
    const viewport = measureViewport(element, { width: element.offsetWidth, height: element.offsetHeight })
    const bounds = content.value ?? visibleContent.value
    const point = bounds ? center(bounds) : { x: 0, y: 0 }
    const visible = visibleContent.value
    const frame = visible && bounds ? {
      width: 2 * Math.max(point.x - visible.x, visible.x + visible.width - point.x),
      height: 2 * Math.max(point.y - visible.y, visible.y + visible.height - point.y),
    } : null
    fittingViewport = true
    viewReference.value = bounds
    return setView(element, point, center(viewport), frame ? fitBoardScale(frame, viewport) : 1)
  }

  function requestInitialFit() {
    if (gesture === graphOpenedAtGesture) initialFitRequested.value = true
  }

  // The scrollbars change client size without resizing the board itself.
  watch([initialFitRequested, viewportFrameSize, canvas], ([requested, size, contentElement], [, previousSize]) => {
    if ((requested || fittingViewport && size !== previousSize) && size.width && size.height && contentElement) void fit()
  }, { flush: 'post' })

  async function focusNode(id: string) {
    cancelScroll()
    const version = gesture
    await nextTick()
    const element = board.value
    const node = options.nodes.value.find(item => item.id === id)
    if (!element?.clientWidth || !element.clientHeight || !node || version !== gesture) return false
    const viewport = measureViewport(element)
    const bounds = nodeCardBounds(node, options.grid.value)
    const readableScale = fitBoardScale(bounds, viewport)
    fittingViewport = false
    return setView(element, center(bounds), center(viewport), Math.max(scale.value, readableScale))
  }

  function zoomTo(nextScale: number, client?: Point) {
    const element = board.value
    if (!element?.clientWidth || !element.clientHeight) return
    const viewport = measureViewport(element)
    const minScale = Math.min(0.5, content.value ? fitBoardScale(content.value, viewport) : 1)
    const zoom = Math.max(minScale, Math.min(2.2, nextScale))
    if (zoom === scale.value) return
    fittingViewport = false
    const anchor = client ?? center(viewport)
    void setView(element, pointAt(anchor.x, anchor.y), anchor, zoom)
  }

  function onWheel(event: WheelEvent) {
    if (event.ctrlKey || event.metaKey) {
      event.preventDefault()
      if (event.deltaY) zoomTo(scale.value * (event.deltaY < 0 ? 1.1 : 1 / 1.1), { x: event.clientX, y: event.clientY })
    } else cancelScroll()
  }

  function movePan(event: MouseEvent) {
    if (!panStart) return
    const { board: element, x, y, left, top } = panStart
    element.scrollTo({ left: left - (event.clientX - x), top: top - (event.clientY - y) })
    event.preventDefault()
  }

  function endPan() {
    if (!panStart) return
    panStart = null
    panning.value = false
    window.removeEventListener('mousemove', movePan)
    window.removeEventListener('mouseup', endPan)
    window.removeEventListener('blur', endPan)
  }

  function startPan(event: MouseEvent) {
    const element = board.value
    if (event.button !== 1 || !element) return
    cancelScroll()
    if (element.scrollWidth > element.clientWidth || element.scrollHeight > element.clientHeight) fittingViewport = false
    panStart = { board: element, x: event.clientX, y: event.clientY, left: element.scrollLeft, top: element.scrollTop }
    panning.value = true
    window.addEventListener('mousemove', movePan)
    window.addEventListener('mouseup', endPan)
    window.addEventListener('blur', endPan)
    event.preventDefault()
  }

  onBeforeUnmount(endPan)
  return { board, canvas, scale, surface, panning, setRouteBounds, resetForGraph, requestInitialFit, pointAt, fit, focusNode, zoomTo, onWheel, startPan, cancelScroll }
}

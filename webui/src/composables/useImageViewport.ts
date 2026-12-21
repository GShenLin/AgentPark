import { computed, onBeforeUnmount, onMounted, ref, type Ref } from 'vue'
import {
  MAX_IMAGE_SCALE,
  MIN_IMAGE_SCALE,
  clampImagePan,
  hasPanOverflow,
  stepImageScale,
  wheelScaleFactor,
  zoomImageAtPoint,
  type ImageViewportMetrics,
} from '../components/imagePreviewViewport'

const DRAG_MOVE_THRESHOLD_PX = 4

export interface UseImageViewportOptions {
  stage: Ref<HTMLElement | null>
  image: Ref<HTMLImageElement | null>
  loaded: Ref<boolean>
  onInteractionStart?: () => void
}

export function useImageViewport({
  stage,
  image,
  loaded,
  onInteractionStart,
}: UseImageViewportOptions) {
  const scale = ref(MIN_IMAGE_SCALE)
  const panX = ref(0)
  const panY = ref(0)
  const dragging = ref(false)
  const animating = ref(false)
  const metrics = ref<ImageViewportMetrics>({
    stageWidth: 0,
    stageHeight: 0,
    baseWidth: 0,
    baseHeight: 0,
  })

  let resizeObserver: ResizeObserver | undefined
  let activePointerId: number | null = null
  let lastPointerMoved = false
  let dragStart = { clientX: 0, clientY: 0, panX: 0, panY: 0, moved: false }

  const canPan = computed(() => loaded.value && hasPanOverflow(scale.value, metrics.value))
  const canZoomIn = computed(() => loaded.value && scale.value < MAX_IMAGE_SCALE - 0.01)
  const canZoomOut = computed(() => loaded.value && scale.value > MIN_IMAGE_SCALE + 0.01)
  const zoomPercent = computed(() => Math.round(scale.value * 100))

  const imageStyle = computed(() => {
    if (scale.value <= MIN_IMAGE_SCALE && panX.value === 0 && panY.value === 0) return undefined
    return {
      transform: `translate3d(${panX.value}px, ${panY.value}px, 0) scale(${scale.value})`,
    }
  })

  function measureViewport() {
    const stageEl = stage.value
    const imgEl = image.value
    metrics.value = {
      stageWidth: stageEl?.clientWidth ?? 0,
      stageHeight: stageEl?.clientHeight ?? 0,
      baseWidth: imgEl?.offsetWidth ?? 0,
      baseHeight: imgEl?.offsetHeight ?? 0,
    }
  }

  function clampCurrentPan() {
    measureViewport()
    const clamped = clampImagePan(panX.value, panY.value, scale.value, metrics.value)
    panX.value = clamped.x
    panY.value = clamped.y
  }

  function handleDragMove(event: PointerEvent) {
    if (!dragging.value || activePointerId !== event.pointerId) return
    const dx = event.clientX - dragStart.clientX
    const dy = event.clientY - dragStart.clientY
    if (Math.hypot(dx, dy) >= DRAG_MOVE_THRESHOLD_PX) {
      dragStart.moved = true
      lastPointerMoved = true
    }
    const clamped = clampImagePan(dragStart.panX + dx, dragStart.panY + dy, scale.value, metrics.value)
    panX.value = clamped.x
    panY.value = clamped.y
  }

  function stopDragging(pointerId?: number) {
    if (pointerId !== undefined && activePointerId !== pointerId) return
    const idToRelease = activePointerId
    dragging.value = false
    activePointerId = null
    window.removeEventListener('pointermove', handleDragMove)
    window.removeEventListener('pointerup', handleDragEnd)
    window.removeEventListener('pointercancel', handleDragEnd)
    if (idToRelease !== null && image.value?.hasPointerCapture?.(idToRelease)) {
      try {
        image.value.releasePointerCapture(idToRelease)
      } catch {
        // Ignore if pointer capture was already released.
      }
    }
  }

  function handleDragEnd(event: PointerEvent) {
    stopDragging(event.pointerId)
  }

  function resetTransform(animate = false) {
    stopDragging()
    animating.value = animate
    scale.value = MIN_IMAGE_SCALE
    panX.value = 0
    panY.value = 0
  }

  function zoomTo(nextScale: number, cursorOffset = { x: 0, y: 0 }, animate = false) {
    if (!loaded.value) return
    measureViewport()
    animating.value = animate
    const next = zoomImageAtPoint(
      { scale: scale.value, x: panX.value, y: panY.value },
      nextScale,
      cursorOffset,
      metrics.value,
    )
    scale.value = next.scale
    panX.value = next.x
    panY.value = next.y
  }

  function zoomIn() {
    zoomTo(stepImageScale(scale.value, 1), { x: 0, y: 0 }, true)
  }

  function zoomOut() {
    zoomTo(stepImageScale(scale.value, -1), { x: 0, y: 0 }, true)
  }

  function resetZoom() {
    resetTransform(true)
  }

  function handleWheel(event: WheelEvent) {
    if (!loaded.value) return
    const stageEl = stage.value
    if (!stageEl) return
    const factor = wheelScaleFactor(event.deltaY, event.deltaMode)
    if (factor === 1) return
    const rect = stageEl.getBoundingClientRect()
    const cursorOffset = {
      x: event.clientX - (rect.left + rect.width / 2),
      y: event.clientY - (rect.top + rect.height / 2),
    }
    zoomTo(scale.value * factor, cursorOffset, false)
  }

  function handlePointerDown(event: PointerEvent) {
    if (!loaded.value) return
    if (event.pointerType === 'mouse' && event.button !== 0) return
    lastPointerMoved = false
    measureViewport()
    if (!hasPanOverflow(scale.value, metrics.value)) return
    event.preventDefault()
    onInteractionStart?.()
    animating.value = false
    dragging.value = true
    activePointerId = event.pointerId
    dragStart = {
      clientX: event.clientX,
      clientY: event.clientY,
      panX: panX.value,
      panY: panY.value,
      moved: false,
    }
    try {
      image.value?.setPointerCapture?.(event.pointerId)
    } catch {
      // Fallback to window listeners below when pointer capture is unavailable.
    }
    window.addEventListener('pointermove', handleDragMove)
    window.addEventListener('pointerup', handleDragEnd)
    window.addEventListener('pointercancel', handleDragEnd)
  }

  function consumeMovedFlag(): boolean {
    if (!lastPointerMoved) return false
    lastPointerMoved = false
    return true
  }

  onMounted(() => {
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver(() => clampCurrentPan())
      if (stage.value) resizeObserver.observe(stage.value)
      if (image.value) resizeObserver.observe(image.value)
    }
    measureViewport()
  })

  onBeforeUnmount(() => {
    stopDragging()
    resizeObserver?.disconnect()
  })

  return {
    scale,
    panX,
    panY,
    dragging,
    animating,
    canPan,
    canZoomIn,
    canZoomOut,
    zoomPercent,
    imageStyle,
    measureViewport,
    resetTransform,
    zoomIn,
    zoomOut,
    resetZoom,
    handleWheel,
    handlePointerDown,
    consumeMovedFlag,
  }
}

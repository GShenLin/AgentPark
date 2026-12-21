import { onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'

export interface ElementFullscreenOptions {
  active?: Ref<boolean>
  handleEscape?: boolean
}

export function useElementFullscreen(
  target: Ref<HTMLElement | null>,
  options: ElementFullscreenOptions = {},
) {
  const fullscreen = ref(false)
  const nativeFullscreen = ref(false)
  let nativeRequested = false

  function isTargetNativeFullscreen(): boolean {
    const element = target.value
    return !!element && typeof document !== 'undefined' && document.fullscreenElement === element
  }

  async function enter(): Promise<void> {
    fullscreen.value = true
    const element = target.value
    if (!element || typeof element.requestFullscreen !== 'function') return
    if (typeof document !== 'undefined' && (document.fullscreenEnabled === false || document.fullscreenElement === element)) {
      nativeFullscreen.value = document.fullscreenElement === element
      return
    }
    nativeRequested = true
    try {
      await element.requestFullscreen()
      nativeFullscreen.value = isTargetNativeFullscreen()
      if (!nativeFullscreen.value) nativeRequested = false
    } catch {
      nativeRequested = false
      nativeFullscreen.value = false
    }
  }

  async function exit(): Promise<void> {
    fullscreen.value = false
    nativeRequested = false
    const shouldExitNative = isTargetNativeFullscreen()
    nativeFullscreen.value = false
    if (shouldExitNative && typeof document !== 'undefined' && typeof document.exitFullscreen === 'function') {
      try {
        await document.exitFullscreen()
      } catch {
        // Ignore if the browser already exited fullscreen.
      }
    }
  }

  function toggle(): void {
    if (fullscreen.value) void exit()
    else void enter()
  }

  function handleFullscreenChange(): void {
    const active = isTargetNativeFullscreen()
    nativeFullscreen.value = active
    if (active) {
      fullscreen.value = true
      nativeRequested = true
    } else if (nativeRequested) {
      fullscreen.value = false
      nativeRequested = false
    }
  }

  function handleKeydown(event: KeyboardEvent): void {
    if (!options.handleEscape || !fullscreen.value || event.defaultPrevented || event.isComposing) return
    if (event.key !== 'Escape') return
    event.preventDefault()
    event.stopImmediatePropagation()
    if (!event.repeat) void exit()
  }

  if (options.active) {
    watch(options.active, active => {
      if (!active && (fullscreen.value || isTargetNativeFullscreen())) {
        void exit()
      }
    })
  }

  onMounted(() => {
    if (typeof document !== 'undefined') {
      document.addEventListener('fullscreenchange', handleFullscreenChange)
    }
    if (options.handleEscape && typeof window !== 'undefined') {
      window.addEventListener('keydown', handleKeydown)
    }
  })

  onBeforeUnmount(() => {
    if (typeof document !== 'undefined') {
      document.removeEventListener('fullscreenchange', handleFullscreenChange)
    }
    if (options.handleEscape && typeof window !== 'undefined') {
      window.removeEventListener('keydown', handleKeydown)
    }
    if (isTargetNativeFullscreen()) {
      void document.exitFullscreen?.().catch(() => {})
    }
  })

  return {
    fullscreen,
    nativeFullscreen,
    enter,
    exit,
    toggle,
  }
}

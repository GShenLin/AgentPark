// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, defineComponent, h, nextTick, ref } from 'vue'
import ImageLightbox from '../src/components/ImageLightbox.vue'
import ImagePreview from '../src/components/ImagePreview.vue'
import * as imagePreviewActions from '../src/imagePreviewActions'

const cleanups: (() => void)[] = []

function defineElementSize(
  element: HTMLElement,
  {
    clientWidth,
    clientHeight,
    offsetWidth = clientWidth,
    offsetHeight = clientHeight,
  }: { clientWidth: number; clientHeight: number; offsetWidth?: number; offsetHeight?: number },
) {
  Object.defineProperty(element, 'clientWidth', { configurable: true, value: clientWidth })
  Object.defineProperty(element, 'clientHeight', { configurable: true, value: clientHeight })
  Object.defineProperty(element, 'offsetWidth', { configurable: true, value: offsetWidth })
  Object.defineProperty(element, 'offsetHeight', { configurable: true, value: offsetHeight })
  element.getBoundingClientRect = () => ({
    left: 0,
    top: 0,
    right: clientWidth,
    bottom: clientHeight,
    width: clientWidth,
    height: clientHeight,
    x: 0,
    y: 0,
    toJSON: () => ({}),
  })
}

function mountLightbox(onClose = vi.fn()) {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const open = ref(true)
  const app = createApp(defineComponent({
    setup() {
      return () => h(ImageLightbox, {
        open: open.value,
        src: '/sample.png',
        alt: 'Sample',
        fileName: 'sample.png',
        onClose: () => {
          onClose()
          open.value = false
        },
      })
    },
  }))
  app.mount(host)
  cleanups.push(() => {
    app.unmount()
    host.remove()
  })
  return { open, onClose }
}

beforeEach(() => {
  vi.useFakeTimers()
})

afterEach(() => {
  for (const cleanup of cleanups.splice(0)) cleanup()
  document.body.innerHTML = ''
  Object.defineProperty(document, 'fullscreenElement', { configurable: true, value: null })
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('ImageLightbox and ImagePreview interactions', () => {
  it('shows copy feedback as a non-layout-shifting overlay that auto-dismisses', async () => {
    vi.spyOn(imagePreviewActions, 'copyPreviewImage').mockResolvedValue(undefined)
    mountLightbox()
    await nextTick()

    const img = document.body.querySelector<HTMLImageElement>('.image-preview-content')!
    img.dispatchEvent(new Event('load'))
    await nextTick()

    img.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 40, clientY: 50 }))
    await nextTick()

    const copyButton = document.body.querySelector<HTMLButtonElement>('.image-preview-menu button')!
    copyButton.click()
    await Promise.resolve()
    await nextTick()

    const feedback = document.body.querySelector<HTMLElement>('.image-preview-feedback[role="status"]')
    expect(feedback).not.toBeNull()
    expect(feedback?.textContent).toBeTruthy()
    expect(feedback?.parentElement?.classList.contains('image-preview')).toBe(true)

    vi.advanceTimersByTime(2600)
    await nextTick()
    vi.advanceTimersByTime(200)
    await nextTick()
    expect(document.body.querySelector('.image-preview-feedback')).toBeNull()
  })

  it('toggles fullscreen on image double-click, exits fullscreen before closing on Escape, and keeps menu inside fullscreen element', async () => {
    const onClose = vi.fn()
    mountLightbox(onClose)
    await nextTick()

    const panel = document.body.querySelector<HTMLElement>('.image-lightbox')!
    const stage = document.body.querySelector<HTMLElement>('.image-preview-stage')!
    const img = document.body.querySelector<HTMLImageElement>('.image-preview-content')!
    defineElementSize(stage, { clientWidth: 1000, clientHeight: 600 })
    defineElementSize(img, { clientWidth: 1000, clientHeight: 500 })
    img.dispatchEvent(new Event('load'))
    await nextTick()

    let nativeEl: Element | null = null
    Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => nativeEl })
    const requestFullscreen = vi.fn(async () => {
      nativeEl = panel
      document.dispatchEvent(new Event('fullscreenchange'))
    })
    const exitFullscreen = vi.fn(async () => {
      nativeEl = null
      document.dispatchEvent(new Event('fullscreenchange'))
    })
    panel.requestFullscreen = requestFullscreen
    document.exitFullscreen = exitFullscreen

    // Zoom in first to confirm fullscreen toggle resets transform.
    stage.dispatchEvent(new WheelEvent('wheel', { bubbles: true, cancelable: true, deltaY: -200, clientX: 500, clientY: 300 }))
    await nextTick()
    expect(img.style.transform).toContain('scale(')

    // Double-click enters fullscreen and resets zoom.
    img.dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true }))
    await Promise.resolve()
    await nextTick()

    expect(requestFullscreen).toHaveBeenCalledOnce()
    expect(panel.classList.contains('is-fullscreen')).toBe(true)
    expect(img.style.transform).toBe('')

    // Context menu stays inside the native fullscreen element so it is visible in the top layer.
    img.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 80 }))
    await nextTick()
    const menu = document.body.querySelector<HTMLElement>('.image-preview-menu')
    expect(menu).not.toBeNull()
    expect(panel.contains(menu)).toBe(true)

    // First Escape closes only the context menu.
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    await nextTick()
    expect(document.body.querySelector('.image-preview-menu')).toBeNull()
    expect(panel.classList.contains('is-fullscreen')).toBe(true)
    expect(onClose).not.toHaveBeenCalled()

    // Next Escape exits fullscreen without closing the lightbox.
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    await Promise.resolve()
    await nextTick()
    expect(exitFullscreen).toHaveBeenCalledOnce()
    expect(panel.classList.contains('is-fullscreen')).toBe(false)
    expect(onClose).not.toHaveBeenCalled()

    // Double-click enters fullscreen again, and double-click again exits fullscreen.
    img.dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true }))
    await Promise.resolve()
    await nextTick()
    expect(panel.classList.contains('is-fullscreen')).toBe(true)

    img.dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true }))
    await Promise.resolve()
    await nextTick()
    expect(panel.classList.contains('is-fullscreen')).toBe(false)

    // Escape when not fullscreen closes the lightbox.
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }))
    await nextTick()
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('zooms with the mouse wheel and pans smoothly when dragging the zoomed image', async () => {
    const onClose = vi.fn()
    mountLightbox(onClose)
    await nextTick()

    const stage = document.body.querySelector<HTMLElement>('.image-preview-stage')!
    const img = document.body.querySelector<HTMLImageElement>('.image-preview-content')!
    defineElementSize(stage, { clientWidth: 1000, clientHeight: 600 })
    defineElementSize(img, { clientWidth: 1000, clientHeight: 600 })
    img.dispatchEvent(new Event('load'))
    await nextTick()

    expect(img.getAttribute('draggable')).toBe('false')
    expect(img.classList.contains('is-pannable')).toBe(false)

    // Click zoom in button twice -> 150% (overflowX=250, overflowY=150)
    const zoomInButton = document.body.querySelectorAll<HTMLButtonElement>('.image-lightbox-controls button')[2]!
    zoomInButton.click()
    await nextTick()
    zoomInButton.click()
    await nextTick()

    expect(img.classList.contains('is-pannable')).toBe(true)
    expect(img.style.transform).toContain('scale(1.5)')

    // Drag image by (120, -80)
    img.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, button: 0, pointerId: 1, pointerType: 'mouse', clientX: 500, clientY: 300 }))
    await nextTick()
    expect(img.classList.contains('is-dragging')).toBe(true)

    window.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, pointerId: 1, pointerType: 'mouse', clientX: 620, clientY: 220 }))
    await nextTick()
    expect(img.style.transform).toBe('translate3d(120px, -80px, 0) scale(1.5)')

    // Clamp extreme drag within bounds (maxX=250, maxY=150)
    window.dispatchEvent(new PointerEvent('pointermove', { bubbles: true, pointerId: 1, pointerType: 'mouse', clientX: 1500, clientY: -500 }))
    await nextTick()
    expect(img.style.transform).toBe('translate3d(250px, -150px, 0) scale(1.5)')

    window.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerId: 1, pointerType: 'mouse', clientX: 1500, clientY: -500 }))
    await nextTick()
    expect(img.classList.contains('is-dragging')).toBe(false)
    expect(onClose).not.toHaveBeenCalled()
  })

  it('supports standalone fullscreen toggle when ImagePreview is used outside ImageLightbox', async () => {
    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(defineComponent({
      setup: () => () => h(ImagePreview, { src: '/embedded.png', alt: 'Embedded' }),
    }))
    app.mount(host)
    cleanups.push(() => {
      app.unmount()
      host.remove()
    })
    await nextTick()

    const root = host.querySelector<HTMLElement>('.image-preview')!
    const img = host.querySelector<HTMLImageElement>('.image-preview-content')!
    img.dispatchEvent(new Event('load'))
    await nextTick()

    img.dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true }))
    await nextTick()
    expect(root.classList.contains('is-standalone-fullscreen')).toBe(true)
    expect(root.querySelector('.image-preview-standalone-toolbar')).not.toBeNull()

    img.dispatchEvent(new MouseEvent('dblclick', { bubbles: true, cancelable: true }))
    await nextTick()
    expect(root.classList.contains('is-standalone-fullscreen')).toBe(false)
  })
})

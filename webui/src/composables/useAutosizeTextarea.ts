import { onScopeDispose, watch, type Ref, type WatchSource } from 'vue'

/** Fallback for textareas styled with field-sizing: content. */
export function useAutosizeTextarea(input: Ref<HTMLTextAreaElement | null>, text: WatchSource<string>) {
  if (typeof CSS === 'undefined' || CSS.supports('field-sizing', 'content')) return

  let frame: number | undefined

  function scheduleResize() {
    if (frame !== undefined) return
    frame = requestAnimationFrame(() => {
      frame = undefined
      const textarea = input.value
      if (!textarea || !textarea.offsetWidth) return
      const scrollTop = textarea.scrollTop
      textarea.style.height = '0px'
      const borderHeight = textarea.offsetHeight - textarea.clientHeight
      textarea.style.height = `${textarea.scrollHeight + borderHeight}px`
      textarea.scrollTop = scrollTop
    })
  }

  watch(input, (textarea, _, onCleanup) => {
    if (!textarea) return
    scheduleResize()
    if (typeof ResizeObserver === 'undefined') return
    let width = textarea.offsetWidth
    const observer = new ResizeObserver(() => {
      if (textarea.offsetWidth === width) return
      width = textarea.offsetWidth
      scheduleResize()
    })
    observer.observe(textarea)
    onCleanup(() => observer.disconnect())
  }, { immediate: true, flush: 'post' })
  watch(text, scheduleResize, { flush: 'post' })
  onScopeDispose(() => {
    if (frame !== undefined) cancelAnimationFrame(frame)
  })
}

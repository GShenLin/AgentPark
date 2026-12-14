import { nextTick, onScopeDispose, watch, type Ref, type WatchSource } from 'vue'
import type { SessionScrollPosition } from './nodeSessionScrollPositions'

const FOLLOW_BOTTOM_THRESHOLD = 80

export function useNodeSessionScroll(
  feed: Ref<HTMLElement | null>,
  position: SessionScrollPosition,
  ready: WatchSource<boolean>,
  content: WatchSource[],
  prepare: (container: HTMLElement) => void,
) {
  let initialized = false
  let loaded = false
  let followingBottom = false

  function isNearBottom(element: HTMLElement) {
    return element.scrollHeight - element.scrollTop - element.clientHeight < FOLLOW_BOTTOM_THRESHOLD
  }

  function rememberPosition() {
    const element = feed.value
    if (!initialized || !loaded || !element || element.clientHeight <= 0) return
    position.top = element.scrollTop
    followingBottom = isNearBottom(element)
    position.atBottom = followingBottom
  }

  function pinToBottomIfFollowing() {
    const element = feed.value
    if (!initialized || !loaded || !followingBottom || !element || element.clientHeight <= 0) return
    if (position.top !== undefined && element.scrollTop < position.top - 2) {
      rememberPosition()
      return
    }
    const bottom = Math.max(0, element.scrollHeight - element.clientHeight)
    if (Math.abs(element.scrollTop - bottom) >= 1) element.scrollTop = bottom
    position.top = element.scrollTop
    position.atBottom = true
  }

  watch(feed, (element, _previous, onCleanup) => {
    if (!element) return
    let observer: ResizeObserver | undefined
    if (typeof ResizeObserver !== 'undefined' && typeof Element !== 'undefined' && element instanceof Element) {
      let lastClientHeight = element.clientHeight
      observer = new ResizeObserver(() => {
        if (element.clientHeight === lastClientHeight) return
        lastClientHeight = element.clientHeight
        pinToBottomIfFollowing()
      })
      observer.observe(element)
    }
    const onMediaLoad = () => pinToBottomIfFollowing()
    if (typeof element.addEventListener === 'function') {
      element.addEventListener('load', onMediaLoad, true)
    }
    onCleanup(() => {
      observer?.disconnect()
      if (typeof element.removeEventListener === 'function') {
        element.removeEventListener('load', onMediaLoad, true)
      }
    })
  }, { immediate: true, flush: 'post' })

  watch([feed, ready, ...content] as const, async ([element, isReady], _previous, onCleanup) => {
    loaded = isReady
    // A live response can arrive before persisted history. Its short layout must
    // never clamp and overwrite the saved reading position.
    if (!element || !isReady) {
      initialized = false
      followingBottom = false
      return
    }
    const wasInitialized = initialized
    const savedTop = position.top
    const stillFollowing = followingBottom && (savedTop === undefined || element.scrollTop >= savedTop - 2)
    const following = savedTop === undefined
      || (!wasInitialized && position.atBottom === true)
      || (wasInitialized && (stillFollowing || isNearBottom(element)))
    let cancelled = false
    onCleanup(() => { cancelled = true })
    await nextTick()
    if (cancelled || feed.value !== element || element.clientHeight === 0) return
    prepare(element)
    const bottom = Math.max(0, element.scrollHeight - element.clientHeight)
    if (following) {
      if (Math.abs(element.scrollTop - bottom) >= 1) element.scrollTop = bottom
      followingBottom = true
      initialized = true
      position.top = element.scrollTop
      position.atBottom = true
      return
    }
    if (!wasInitialized) {
      const destination = Math.min(savedTop ?? 0, bottom)
      if (Math.abs(element.scrollTop - destination) >= 1) element.scrollTop = destination
    }
    initialized = true
    rememberPosition()
  }, { immediate: true, flush: 'pre' })

  // Capture synchronously before the feed disappears, including a scroll whose
  // browser event has not been delivered yet.
  onScopeDispose(rememberPosition)
  return { rememberPosition }
}

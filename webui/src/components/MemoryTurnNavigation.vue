<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { t } from '../i18n'
import type { FeedTurnEntry } from './memoryFeedTools'
import { extractMemoryMessageText } from './memoryMessageText'
import { memoryMessageTime } from './memoryMessageTime'

const props = defineProps<{
  container: HTMLElement
  turns: readonly FeedTurnEntry[]
  scrollTop?: number
  renderedRows: readonly unknown[]
  jumpToVirtualTurn: (key: string) => boolean
}>()

const rail = ref<HTMLElement | null>(null)
const activeKey = ref('')
const pointerInside = ref(false)
const keyboardFocus = ref(false)
let anchors: HTMLElement[] = []
let jumped: { key: string; top: number } | undefined

const markers = computed(() => props.turns.map(({ key, userMessage }, index) => {
  const text = extractMemoryMessageText(userMessage)
  const attachments = userMessage.parts.flatMap(part => {
    if (part.type !== 'resource') return []
    const { name, uri } = part.resource
    return [name || uri?.split(/[\\/]/).pop() || t('memory.file.kind.file')]
  })
  const summary = text.replace(/\s+/g, ' ').trim() || attachments.join(' · ') || t('memory.userTurn')
  const time = memoryMessageTime(userMessage.created_at, true)
  const heading = [`${t('memory.turn')} ${index + 1}`, time].filter(Boolean).join(' · ')
  const brief = summary.length > 72 ? `${summary.slice(0, 72)}…` : summary
  return { key, summary, label: `${heading} · ${brief}` }
}))
const open = computed(() => pointerInside.value || keyboardFocus.value)

function focusMarker(event: FocusEvent) {
  keyboardFocus.value = (event.currentTarget as HTMLButtonElement).matches(':focus-visible')
}

function closePanel() {
  pointerInside.value = false
  keyboardFocus.value = false
}

function syncActiveTurn() {
  if (!anchors.length) {
    activeKey.value = ''
    return
  }
  const { container } = props
  if (jumped && Math.abs(container.scrollTop - jumped.top) < 1) {
    activeKey.value = jumped.key
    return
  }
  jumped = undefined
  const remaining = container.scrollHeight - container.clientHeight - container.scrollTop
  if (remaining <= 1) {
    activeKey.value = anchors[anchors.length - 1]!.dataset.turnKey!
    return
  }

  // Find the last turn whose start has reached the top of the reading area.
  const readingTop = container.getBoundingClientRect().top + Math.min(48, container.clientHeight / 5)
  let start = 0
  let end = anchors.length
  while (start + 1 < end) {
    const middle = Math.floor((start + end) / 2)
    if (anchors[middle]!.getBoundingClientRect().top <= readingTop) start = middle
    else end = middle
  }
  activeKey.value = anchors[start]!.dataset.turnKey!
}

function jumpToTurn(key: string) {
  if (props.jumpToVirtualTurn(key)) {
    activeKey.value = key
    closePanel()
    return
  }
  const anchor = anchors.find(element => element.dataset.turnKey === key)
  if (!anchor) return
  const { container } = props
  container.style.scrollPaddingBlockStart = getComputedStyle(container).paddingBlockStart
  // Let the browser reveal deferred content and resolve its actual position.
  // A cached pixel offset becomes stale as offscreen turns acquire real heights.
  anchor.scrollIntoView({ block: 'start', inline: 'nearest', behavior: 'instant' })
  jumped = { key, top: container.scrollTop }
  activeKey.value = key
  closePanel()
}

watch([() => props.container, () => props.turns, () => props.renderedRows], ([container]) => {
  anchors = Array.from(container.querySelectorAll<HTMLElement>('[data-turn-key]'))
  if (!anchors.some(element => element.dataset.turnKey === jumped?.key)) jumped = undefined
  syncActiveTurn()
}, { immediate: true, flush: 'post' })

watch(() => props.scrollTop, syncActiveTurn, { flush: 'post' })
watch(() => props.container, (container, _, onCleanup) => {
  const observer = new ResizeObserver(syncActiveTurn)
  observer.observe(container)
  container.addEventListener('scrollend', syncActiveTurn)
  onCleanup(() => {
    observer.disconnect()
    container.removeEventListener('scrollend', syncActiveTurn)
  })
}, { immediate: true, flush: 'post' })

watch([rail, activeKey], ([element]) => {
  const button = element?.querySelector<HTMLElement>('[aria-current="location"]')
  if (!element || !button) return
  const railBounds = element.getBoundingClientRect()
  const buttonBounds = button.getBoundingClientRect()
  if (buttonBounds.top < railBounds.top) element.scrollTop += buttonBounds.top - railBounds.top
  else if (buttonBounds.bottom > railBounds.bottom) element.scrollTop += buttonBounds.bottom - railBounds.bottom
}, { flush: 'post' })
</script>

<template>
  <nav class="turn-navigation" :aria-label="t('memory.turn')">
    <div class="turn-panel" :class="{ open }" @pointerenter="pointerInside = $event.pointerType === 'mouse'" @pointerleave="pointerInside = false"
      @keydown.esc.stop.prevent="closePanel">
      <div ref="rail" class="turn-list">
        <button v-for="marker in markers" :key="marker.key" type="button" class="turn-marker"
          :aria-current="marker.key === activeKey ? 'location' : undefined" :aria-label="marker.label"
          @focus="focusMarker" @blur="keyboardFocus = false"
          @click="jumpToTurn(marker.key)">
          <span class="turn-marker-label" aria-hidden="true">{{ marker.summary }}</span>
          <span class="turn-dot" aria-hidden="true" />
        </button>
      </div>
    </div>
  </nav>
</template>

<style scoped>
.turn-navigation {
  position: relative;
  z-index: 1;
  flex: 0 0 28px;
  pointer-events: none;
}
.turn-panel {
  position: absolute;
  inset-block-start: 50%;
  inset-inline-end: 0;
  display: flex;
  inline-size: 28px;
  max-block-size: min(75%, 420px);
  transform: translateY(-50%);
  border: 1px solid transparent;
  border-radius: 12px;
  pointer-events: auto;
  transition: inline-size 200ms ease, background-color 180ms ease, border-color 180ms ease, box-shadow 180ms ease;
}
.turn-panel.open {
  inline-size: min(300px, 44cqi);
  background: var(--bg-primary);
  border-color: var(--border-subtle);
  box-shadow: var(--shadow-md);
}
.turn-list {
  flex: 1;
  min-inline-size: 0;
  padding-block: 3px;
  overflow-y: auto;
  overscroll-behavior: contain;
  scrollbar-width: none;
}
.turn-marker {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 26px;
  align-items: center;
  inline-size: 100%;
  min-height: 28px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  color: var(--text-secondary);
  background: transparent;
  cursor: pointer;
  font-size: 13px;
}
.turn-marker-label {
  overflow: hidden;
  padding-inline-start: 0;
  opacity: 0;
  transform: translateX(5px);
  text-align: end;
  text-overflow: ellipsis;
  white-space: nowrap;
  transition: opacity 140ms ease, transform 200ms ease;
}
.open .turn-marker-label { padding-inline-start: 10px; opacity: 1; transform: translateX(0); }
.turn-dot {
  justify-self: center;
  inline-size: 6px;
  block-size: 5px;
  border-radius: 99px;
  background: currentColor;
  transition: inline-size 180ms ease, background-color 180ms ease;
}
.turn-marker[aria-current='location'] { color: var(--text-primary); }
.turn-marker[aria-current='location'] .turn-dot, .turn-marker:hover .turn-dot { inline-size: 15px; }
.turn-marker:hover { background: var(--bg-hover); color: var(--text-primary); }
.turn-marker:focus-visible { outline: 2px solid var(--text-primary); outline-offset: -2px; }
@media (pointer: coarse) {
  .turn-navigation { flex-basis: 36px; }
  .turn-panel { inline-size: 36px; }
  .turn-marker { grid-template-columns: minmax(0, 1fr) 34px; min-height: 44px; }
}
@media (prefers-reduced-motion: reduce) {
  .turn-panel, .turn-marker-label, .turn-dot { transition: none; }
}
</style>

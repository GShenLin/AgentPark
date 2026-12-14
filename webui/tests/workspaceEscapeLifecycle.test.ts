import { afterEach, expect, test, vi } from 'vitest'
import { createRenderer, defineComponent, nextTick, ref, shallowRef } from 'vue'
import { useDialogLifecycle } from '../src/composables/useDialogLifecycle'
import { resolveWorkspaceEscapeAction } from '../src/workspaceKeyboard'

// Exercise actual dialog lifecycle listeners and workspace routing on the same
// event target, including both possible listener registration orders.
const renderer = createRenderer<object, object>({
  createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
  insert() {}, remove() {}, setText() {}, setElementText() {}, patchProp() {},
  parentNode: () => null, nextSibling: () => null,
})
const disposers: (() => void)[] = []
afterEach(() => { for (const dispose of disposers.splice(0)) dispose(); vi.unstubAllGlobals() })

test.each([true, false])('node dialog closes before workspace (workspace registered first: %s)', async first => {
  const events = new EventTarget()
  const closeWorkspace = vi.fn()
  const open = ref(true)
  const panel = shallowRef<HTMLElement | null>(null)
  const dialog = {
    closest: () => null, getClientRects: () => [1], contains: () => false, focus() {},
  } as unknown as HTMLElement
  vi.stubGlobal('window', events)
  vi.stubGlobal('HTMLElement', class {})
  vi.stubGlobal('document', {
    activeElement: null,
    querySelectorAll: () => open.value ? [dialog] : [],
  })
  const onWorkspace = (raw: Event) => {
    const event = raw as KeyboardEvent
    if (resolveWorkspaceEscapeAction(event, {
      activeView: 'board', hasBlockingDialog: open.value, isDesktopWindow: true,
    }) === 'close-window') closeWorkspace()
  }
  if (first) events.addEventListener('keydown', onWorkspace)
  const app = renderer.createApp(defineComponent({
    setup() {
      useDialogLifecycle(panel, open, () => { open.value = false })
      return () => null
    },
  }))
  app.mount({})
  panel.value = dialog
  disposers.push(() => app.unmount())
  await nextTick()
  if (!first) events.addEventListener('keydown', onWorkspace)
  const press = (repeat = false) => events.dispatchEvent(Object.assign(new Event('keydown', { cancelable: true }), {
    key: 'Escape', repeat, isComposing: false,
  }))
  // A held key cannot dismiss the initial dialog either.
  press(true)
  expect(open.value).toBe(true)
  press()
  expect(open.value).toBe(false)
  expect(closeWorkspace).not.toHaveBeenCalled()
  await nextTick()
  press(true)
  expect(closeWorkspace).not.toHaveBeenCalled()
  press()
  expect(closeWorkspace).toHaveBeenCalledTimes(1)
})

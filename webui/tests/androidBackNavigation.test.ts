// @vitest-environment happy-dom
import { afterEach, expect, test, vi } from 'vitest'
import { createApp, h } from 'vue'
import { handleAndroidBack, useAndroidPageBack } from '../src/mobile/androidBackNavigation'

const cleanup: Array<() => void> = []
afterEach(() => {
  cleanup.splice(0).reverse().forEach(dispose => dispose())
  document.body.replaceChildren()
})

function mountPage(back: () => boolean) {
  const container = document.createElement('div')
  document.body.append(container)
  const app = createApp({
    setup() {
      useAndroidPageBack(back)
      return () => h('main')
    },
  })
  app.mount(container)
  const unmount = () => app.unmount()
  cleanup.push(unmount)
}

test('Android back closes a native sheet before navigating its page', () => {
  const back = vi.fn(() => true)
  mountPage(back)
  const dialog = document.createElement('dialog')
  document.body.append(dialog)
  dialog.showModal()
  const cancel = vi.fn((event: Event) => { event.preventDefault(); dialog.close() })
  dialog.addEventListener('cancel', cancel)

  expect(handleAndroidBack(document)).toBe(true)
  expect(cancel).toHaveBeenCalledOnce()
  expect(dialog.open).toBe(false)
  expect(back).not.toHaveBeenCalled()
  expect(handleAndroidBack(document)).toBe(true)
  expect(back).toHaveBeenCalledOnce()
})

test('a custom dialog consumes back before the page, and pages release their handlers', () => {
  const back = vi.fn(() => false)
  mountPage(back)
  const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') event.preventDefault() }
  window.addEventListener('keydown', escape, { once: true })

  expect(handleAndroidBack(document)).toBe(true)
  expect(back).not.toHaveBeenCalled()
  expect(handleAndroidBack(document)).toBe(false)
  expect(back).toHaveBeenCalledOnce()
  cleanup.pop()?.()
  expect(handleAndroidBack(document)).toBe(false)
  expect(back).toHaveBeenCalledOnce()
})

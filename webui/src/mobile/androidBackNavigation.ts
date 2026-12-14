import { onBeforeUnmount, onMounted } from 'vue'

type BackHandler = () => boolean
const pageHandlers: BackHandler[] = []

export function useAndroidPageBack(handler: BackHandler) {
  onMounted(() => pageHandlers.push(handler))
  onBeforeUnmount(() => {
    const index = pageHandlers.lastIndexOf(handler)
    if (index !== -1) pageHandlers.splice(index, 1)
  })
}

export function handleAndroidBack(document: Document): boolean {
  const focus = document.activeElement
  const dialogs = document.querySelectorAll<HTMLDialogElement>('dialog[open]')
  const dialog = focus?.closest<HTMLDialogElement>('dialog[open]')
    ?? dialogs[dialogs.length - 1]
  if (dialog) {
    if (dialog.dispatchEvent(new Event('cancel', { cancelable: true }))) dialog.close()
    return true
  }

  const escape = new KeyboardEvent('keydown', { key: 'Escape', cancelable: true, bubbles: true })
  if (!(focus ?? document).dispatchEvent(escape)) return true
  return [...pageHandlers].reverse().some(handler => handler())
}

export function installAndroidBackNavigation() {
  if (!/\bAgentParkAndroid\//.test(navigator.userAgent)) return
  window.addEventListener('agentpark:android-back', event => {
    if (handleAndroidBack(document)) event.preventDefault()
  })
}

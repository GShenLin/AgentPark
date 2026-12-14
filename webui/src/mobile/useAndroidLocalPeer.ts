import { onMounted, onUnmounted, ref } from 'vue'

export const localWorkspaceHref = '/__agentpark_android__/local-workspace'

export function useAndroidLocalPeer() {
  const id = ref('')
  let observer: MutationObserver | undefined
  onMounted(() => {
    if (!/\bAgentParkAndroid\//.test(navigator.userAgent)) return
    const root = document.documentElement
    const key = 'data-agentpark-local-peer'
    const read = () => { id.value = root.getAttribute(key) || '' }
    read()
    observer = new MutationObserver(read)
    observer.observe(root, { attributes: true, attributeFilter: [key] })
  })
  onUnmounted(() => observer?.disconnect())
  return id
}

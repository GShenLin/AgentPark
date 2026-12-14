import { provide, ref, watch } from 'vue'
import { mobileOfflineHistory, parseOfflineHistoryAccess, rememberOfflineHistoryAccess, removeOfflineChats,
  saveOfflineChat, storedOfflineHistoryAccess, type OfflineHistoryAccess } from './offlineHistory'
import type { Device } from './portalDirectoryTypes'

export function usePortalOfflineHistory(enabled: boolean, connectedDevice: () => Device | undefined) {
  const access = ref<OfflineHistoryAccess>()
  const open = ref(false)

  function clear() {
    if (!enabled) return
    access.value = undefined
    open.value = false
    rememberOfflineHistoryAccess(undefined)
  }

  function accept(response: Response) {
    if (!enabled) return
    const grant = parseOfflineHistoryAccess({
      scope: response.headers.get('X-AgentPark-History-Scope'),
      expires_at: Number(response.headers.get('X-AgentPark-History-Expires')),
    })
    if (!grant) { clear(); return }
    if (access.value?.scope === grant.scope && access.value.expires_at === grant.expires_at) return
    access.value = grant
    rememberOfflineHistoryAccess(grant)
  }

  function restore() {
    if (!enabled) return false
    const grant = storedOfflineHistoryAccess()
    if (!grant) { clear(); return false }
    access.value = grant
    return true
  }

  async function discard() {
    const scope = access.value?.scope
    clear()
    if (scope) await removeOfflineChats(scope).catch(error => console.warn('Unable to clear offline chats', error))
  }

  function show() { if (access.value) open.value = true }

  watch(access, (grant, _, onCleanup) => {
    if (!grant) return
    const expiry = setTimeout(clear, grant.expires_at * 1000 - Date.now())
    onCleanup(() => clearTimeout(expiry))
  }, { flush: 'sync' })

  if (enabled) provide(mobileOfflineHistory, {
    access, open: show,
    save(target, messages) {
      const grant = access.value
      const device = connectedDevice()
      if (!grant || !device) return
      void saveOfflineChat(grant, device.peer_id, device.name, target, messages)
        .catch(error => console.warn('Unable to save offline chat', error))
    },
  })

  return { access, open, show, accept, restore, clear, discard }
}

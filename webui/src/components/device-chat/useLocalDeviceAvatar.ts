import { onMounted, onScopeDispose, ref } from 'vue'
import { getActiveApiBase } from '../../api'
import { deviceChatApi, type ChatAvatar } from '../../deviceChatApi'

const avatarEvent = 'agentpark:device-avatar-changed'
type AvatarChange = { base: string; avatar: ChatAvatar }

declare global {
  interface WindowEventMap {
    'agentpark:device-avatar-changed': CustomEvent<AvatarChange>
  }
}

export function notifyLocalDeviceAvatarSaved(base: string, avatar: ChatAvatar) {
  window.dispatchEvent(new CustomEvent<AvatarChange>(avatarEvent, { detail: { base, avatar } }))
}

export function useLocalDeviceAvatar() {
  const avatar = ref<ChatAvatar>()
  const loading = ref(false)
  const error = ref('')
  let request: AbortController | undefined

  function resetRequest() {
    request?.abort()
    request = undefined
    loading.value = false
    error.value = ''
  }

  async function load() {
    resetRequest()
    const base = getActiveApiBase()
    const active = new AbortController()
    request = active
    loading.value = true
    try {
      const profile = await deviceChatApi(base, active.signal).profile()
      if (!active.signal.aborted && base === getActiveApiBase()) {
        avatar.value = profile.avatar
      }
    } catch (cause) {
      if (!active.signal.aborted && base === getActiveApiBase()) {
        error.value = cause instanceof Error ? cause.message : String(cause)
      }
    } finally {
      if (request === active) {
        request = undefined
        loading.value = false
      }
    }
  }

  function onAvatarChange(event: CustomEvent<AvatarChange>) {
    if (event.detail.base !== getActiveApiBase()) return
    resetRequest()
    avatar.value = event.detail.avatar
  }

  function onBaseChange() {
    resetRequest()
    avatar.value = undefined
  }

  onMounted(() => {
    window.addEventListener(avatarEvent, onAvatarChange)
    window.addEventListener('agentpark:api-base-changed', onBaseChange)
  })
  onScopeDispose(() => {
    window.removeEventListener(avatarEvent, onAvatarChange)
    window.removeEventListener('agentpark:api-base-changed', onBaseChange)
    request?.abort()
  })

  return { avatar, loading, error, load }
}

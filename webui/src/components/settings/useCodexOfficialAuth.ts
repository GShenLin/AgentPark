import { onBeforeUnmount, ref } from 'vue'
import { getProviderAuthStatus, startProviderLogin, submitProviderLoginCode, type CodexAuthStatus } from '../../settingsApi'


export function useCodexOfficialAuth() {
  const status = ref<CodexAuthStatus | null>(null)
  const busy = ref(false)
  const error = ref('')
  const loginLink = ref<{ provider: string; url: string; manualCode: boolean; manualCodePrompt?: string } | null>(null)
  let statusTimer = 0
  let activeProvider = 'openai'
  let generation = 0
  let stopFocusListener: (() => void) | null = null

  function stopStatusPolling() {
    if (statusTimer) window.clearTimeout(statusTimer)
    statusTimer = 0
    stopFocusListener?.()
    stopFocusListener = null
  }

  function startStatusPolling(provider: string, baseline: CodexAuthStatus | null) {
    stopStatusPolling()
    let attempts = 0
    let pollingNow = false
    const poll = async () => {
      if (provider !== activeProvider || pollingNow) return
      pollingNow = true
      const timer = statusTimer
      attempts += 1
      try {
        await loadStatus(provider)
      } finally {
        pollingNow = false
      }
      if (timer !== statusTimer || provider !== activeProvider) return
      const next = status.value
      const completed = !error.value && next && (provider === 'openai'
        ? next.loginPending === false
        : next.authorized && (!baseline?.authorized || next.activeAccountId !== baseline.activeAccountId))
      if (completed || attempts >= 180) {
        loginLink.value = null
        stopStatusPolling()
      } else {
        statusTimer = window.setTimeout(poll, 2000)
      }
    }
    if (typeof window !== 'undefined' && typeof document !== 'undefined') {
      const triggerImmediatePoll = () => {
        if (document.visibilityState === 'hidden') return
        void poll()
      }
      window.addEventListener('focus', triggerImmediatePoll)
      document.addEventListener('visibilitychange', triggerImmediatePoll)
      stopFocusListener = () => {
        window.removeEventListener('focus', triggerImmediatePoll)
        document.removeEventListener('visibilitychange', triggerImmediatePoll)
      }
    }
    statusTimer = window.setTimeout(poll, 2000)
  }

  async function loadStatus(provider = activeProvider) {
    if (provider !== activeProvider) {
      generation++
      stopStatusPolling()
      loginLink.value = null
      status.value = null
      error.value = ''
      busy.value = false
    }
    activeProvider = provider
    if (!provider) return
    const scope = generation
    try {
      const next = await getProviderAuthStatus(provider)
      if (scope === generation) {
        status.value = next
        error.value = ''
      }
    } catch (loadError) {
      if (scope === generation) {
        error.value = String((loadError as Error)?.message || loadError)
      }
    }
  }

  async function beginLogin(provider = activeProvider) {
    if (!provider || provider !== activeProvider) return
    const scope = generation
    busy.value = true
    error.value = ''
    loginLink.value = null
    const loginWindow = window.open('about:blank', '_blank')
    try {
      await loadStatus(provider)
      if (scope !== generation) {
        loginWindow?.close()
        return
      }
      const baseline = status.value
      const login = await startProviderLogin(provider)
      if (scope !== generation) {
        loginWindow?.close()
        return
      }
      startStatusPolling(provider, baseline)
      if (loginWindow) {
        loginWindow.opener = null
        loginWindow.location.href = login.authUrl
        if (login.manualCode) {
          loginLink.value = {
            provider,
            url: login.authUrl,
            manualCode: true,
            manualCodePrompt: login.manualCodePrompt,
          }
          await submitManualCode(provider, login.manualCodePrompt)
        }
      } else {
        loginLink.value = {
          provider,
          url: login.authUrl,
          manualCode: Boolean(login.manualCode),
          manualCodePrompt: login.manualCodePrompt,
        }
      }
    } catch (loginError) {
      loginWindow?.close()
      if (scope === generation) error.value = String((loginError as Error)?.message || loginError)
    } finally {
      if (scope === generation) busy.value = false
    }
  }

  async function submitManualCode(provider: string, promptMessage?: string) {
    if (provider !== activeProvider) return
    const scope = generation
    const defaultPrompt = provider === 'doubao'
      ? '完成火山方舟 SSO 登录后，请粘贴页面显示的 base64 授权码。'
      : '完成授权登录后，请粘贴授权码或最终跳转 URL。'
    const code = window.prompt(promptMessage || loginLink.value?.manualCodePrompt || defaultPrompt)
    if (!code?.trim()) return
    try {
      const next = await submitProviderLoginCode(provider, code.trim())
      if (scope !== generation) return
      setStatus(next)
      loginLink.value = null
      stopStatusPolling()
    } catch (cause) {
      if (scope === generation) error.value = (cause as Error).message
    }
  }

  onBeforeUnmount(() => {
    generation++
    stopStatusPolling()
  })

  function setStatus(value: CodexAuthStatus) {
    status.value = value
    error.value = ''
  }

  return { status, busy, error, loginLink, loadStatus, beginLogin, setStatus, submitManualCode }
}

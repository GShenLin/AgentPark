// @vitest-environment happy-dom
import { createApp, nextTick } from 'vue'
import { expect, it, vi } from 'vitest'
import NativeAccount from '../src/components/settings/AntigravityNativeAccount.vue'

const request = vi.hoisted(() => vi.fn())
vi.mock('../src/api', () => ({ getActiveApiBase: () => '', requestApiJson: request }))
vi.mock('../src/i18n', () => ({ t: (key: string) => key }))

it('dispatches each visible account action, queries usage on demand, and displays request errors', async () => {
  const status = { credentialPresent: true, accounts: [{ id: 'one', email: 'one@test.com' }],
    activeAccountId: null, loginRunning: false, loginError: null, email: null }
  request.mockResolvedValue(status)
  const el = document.createElement('div')
  const app = createApp(NativeAccount)
  app.mount(el)
  const settle = async () => { await Promise.resolve(); await nextTick() }
  const click = async (label: string) => {
    const button = Array.from(el.querySelectorAll('button')).find(b => b.textContent?.trim() === label)
    expect(button?.disabled).toBe(false)
    button!.click(); await settle()
  }
  try {
    await settle()
    expect(Array.from(el.querySelectorAll('.oauth-status-card > :first-child.provider-account-actions button'),
      button => button.textContent)).toEqual(['addOAuthAccount', 'agySync', 'agyImport'].map(key => `settingsDetail.${key}`))
    for (const [label, path, method] of [
      ['settingsDetail.addOAuthAccount', 'login', 'POST'], ['settingsDetail.agySync', 'sync-local', 'POST'], ['settingsDetail.agyImport', 'import-local', 'POST'],
      ['settingsDetail.selectAccount', 'accounts/one/activate', 'POST'], ['common.remove', 'accounts/one', 'DELETE'],
    ]) {
      await click(label)
      expect(request).toHaveBeenLastCalledWith('', `/api/harness-auth/antigravity/${path}`, { method, cache: 'no-store' })
    }

    request.mockResolvedValueOnce({
      checkedAt: 1700000000,
      tier: 'Google AI Ultra',
      email: 'one@test.com',
      items: [{ label: 'Gemini', remainingPercent: 80, usedPercent: 20, resetAt: null, detail: null }],
      raw: { tier: 'Google AI Ultra' },
    })
    await click('settingsDetail.nativeQueryUsage')
    expect(request.mock.calls.at(-1)?.[1]).toBe('/api/harness-auth/antigravity/usage')
    expect(el.textContent).toContain('Google AI Ultra')
    expect(el.textContent).toContain('80%')

    request.mockRejectedValueOnce(new Error('Not logged in'))
    await click('settingsDetail.agyImport')
    expect(el.querySelector('[role=alert]')?.textContent).toBe('Not logged in')
    await click('settingsDetail.agyRefresh')
    expect(el.querySelector('[role=alert]')).toBeNull()
  } finally { app.unmount() }
})

// @vitest-environment happy-dom
import { createApp, nextTick } from 'vue'
import { expect, it, vi } from 'vitest'
import ProviderOfficialAuthControl from '../src/components/settings/ProviderOfficialAuthControl.vue'
import type { CodexAuthStatus } from '../src/settingsApi'

const api = vi.hoisted(() => ({
  addProviderApiKeyAccount: vi.fn(), activateProviderAccount: vi.fn(), deleteProviderAccount: vi.fn(),
}))
vi.mock('../src/settingsApi', () => api)

it.each(['doubao', 'deepseek'])('%s provides API-key operations through the common account panel', async provider => {
  const id = `${provider}-test`
  const status: CodexAuthStatus = {
    authorized: true, email: '', planType: '', accountIdSuffix: '', expiresAt: '', needsRefresh: false,
    authPath: '', error: '', accounts: [{ id, identity: 'test', alias: '', kind: 'api_key', active: false, needsReauth: false }],
  }
  for (const fn of Object.values(api)) fn.mockReset().mockResolvedValue(status)
  const root = document.createElement('div')
  const onAccount = vi.fn()
  const app = createApp(ProviderOfficialAuthControl, { providerAuthId: provider, busy: false, error: '', status, onAccount })
  const settle = async () => { await Promise.resolve(); await nextTick() }
  app.mount(root)
  try {
    const buttons = root.querySelectorAll<HTMLButtonElement>('.provider-account-actions button')
    expect(Array.from(buttons, b => b.dataset.action)).toEqual(['add'])
    buttons[0]!.click(); await nextTick()
    const form = root.querySelector('form')!
    for (const [index, value] of ['alias', 'account', 'test-only-key'].entries()) {
      const input = form.querySelectorAll('input')[index]!
      input.value = value
      input.dispatchEvent(new Event('input'))
    }
    form.dispatchEvent(new Event('submit', { cancelable: true })); await settle()
    expect(api.addProviderApiKeyAccount).toHaveBeenCalledWith(provider, { alias: 'alias', identity: 'account', apiKey: 'test-only-key' })
    expect(root.querySelector('form')).toBeNull()
    const row = root.querySelector('.oauth-account-row')!
    row.querySelector('button')!.click(); await settle()
    expect(api.activateProviderAccount).toHaveBeenCalledWith(provider, id)
    expect(onAccount).toHaveBeenCalledWith(id)
    row.querySelector<HTMLButtonElement>('.danger-button')!.click(); await settle()
    expect(api.deleteProviderAccount).toHaveBeenCalledWith(provider, id)
  } finally { app.unmount() }
})

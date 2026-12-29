// @vitest-environment happy-dom
import { createApp, nextTick, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ProviderSelect from '../src/components/ProviderSelect.vue'
import LocalNativeAccountDetail from '../src/components/settings/LocalNativeAccountDetail.vue'
import ModelProviderSettingsForm from '../src/components/settings/ModelProviderSettingsForm.vue'
import ProviderCredentialsManager from '../src/components/settings/ProviderCredentialsManager.vue'
import type { CodexAuthStatus } from '../src/settingsApi'

vi.mock('../src/api', async original => ({
  ...await original<typeof import('../src/api')>(),
  requestApiJson: vi.fn().mockResolvedValue({ pending: false, devices: [] }),
}))

const nativeApi = vi.hoisted(() => ({
  getLocalNativeAccount: vi.fn(),
  getLocalCodexQuota: vi.fn(),
  importLocalCliAccount: vi.fn(),
  syncLocalCliCredentials: vi.fn(),
  applyLocalCliAccount: vi.fn(),
  startLocalCliLogin: vi.fn(),
}))

vi.mock('../src/nativeAccountApi', async (original) => ({
  ...await original<typeof import('../src/nativeAccountApi')>(),
  ...nativeApi,
}))
vi.mock('../src/components/settings/AccountCliManagementSection.vue', () => ({
  default: { template: '<div />' },
}))
vi.mock('../src/components/settings/AntigravityNativeAccount.vue', () => ({
  default: { template: '<div class="antigravity-native-stub" />' },
}))

const api = vi.hoisted(() => ({
  getProviderLimits: vi.fn(),
  getProviderAuthStatus: vi.fn(),
  startProviderLogin: vi.fn(),
  submitProviderLoginCode: vi.fn(),
  addProviderApiKeyAccount: vi.fn(),
  addProviderCustomEndpoint: vi.fn(),
  updateProviderCustomEndpoint: vi.fn(),
  deleteProviderCustomEndpoint: vi.fn(),
  activateProviderAccount: vi.fn(),
  deleteProviderAccount: vi.fn(),
  getApiKeyAliases: vi.fn(),
  addApiKeyAlias: vi.fn(),
}))

vi.mock('../src/settingsApi', () => api)
vi.mock('../src/codexCredentialSyncApi', () => ({
  importLocalCodexAccount: vi.fn(),
  syncLocalCodexCredentials: vi.fn(),
}))
vi.mock('../src/components/settings/CodexAccountQuota.vue', () => ({
  default: { template: '<div />' },
}))

function buildStatus(): CodexAuthStatus {
  return {
    provider: 'openai',
    authorized: true,
    email: 'owner@example.test',
    planType: 'plus',
    accountIdSuffix: '123456',
    expiresAt: '',
    needsRefresh: false,
    authPath: '',
    error: '',
    activeAccountId: 'oauth1111111',
    accounts: [
      { id: 'oauth1111111', alias: 'Official OAuth', identity: 'owner@example.test', kind: 'oauth', endpointId: '', baseUrl: '', active: true, needsReauth: false },
      { id: 'offkey222222', alias: 'Official Key', identity: 'Official Key', kind: 'api_key', endpointId: '', baseUrl: '', active: false, needsReauth: false },
      { id: 'custk3333333', alias: 'OR Primary', identity: 'OR Primary', kind: 'api_key', endpointId: 'ep1111111111', baseUrl: 'https://openrouter.ai/api/v1', active: false, needsReauth: false },
      { id: 'custk4444444', alias: 'OR Backup', identity: 'OR Backup', kind: 'api_key', endpointId: 'ep1111111111', baseUrl: 'https://openrouter.ai/api/v1', active: false, needsReauth: false },
    ],
    customEndpoints: [
      { id: 'ep1111111111', baseUrl: 'https://openrouter.ai/api/v1', label: 'OpenRouter' },
    ],
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  api.getProviderLimits.mockResolvedValue(null)
  api.getProviderAuthStatus.mockResolvedValue(buildStatus())
  api.getApiKeyAliases.mockResolvedValue({ names: [] })
})

describe('ProviderCredentialsManager & ModelProviderSettingsForm unified activation', () => {
  it('shows official OAuth, official API keys, and custom endpoint keys with mutually exclusive Activate controls', async () => {
    const authMode = ref('codex')
    const authAccountId = ref('oauth1111111')
    const baseUrl = ref('https://chatgpt.com/backend-api/codex')
    const status = ref<CodexAuthStatus>(buildStatus())
    const activations: unknown[] = []

    const root = document.createElement('div')
    const app = createApp({
      components: { ProviderCredentialsManager },
      setup() {
        return {
          authMode,
          authAccountId,
          baseUrl,
          status,
          onActivate(selection: any) {
            activations.push(selection)
            if (selection.kind === 'oauth') {
              authMode.value = 'codex'
              authAccountId.value = selection.accountId
              baseUrl.value = 'https://chatgpt.com/backend-api/codex'
            } else {
              authMode.value = 'api_key'
              authAccountId.value = selection.accountId
              baseUrl.value = selection.baseUrl
            }
          },
          onStatus(next: CodexAuthStatus) {
            status.value = next
          },
        }
      },
      template: `
        <ProviderCredentialsManager
          provider-type="openai"
          provider-auth-id="openai"
          :auth-mode="authMode"
          :auth-account-id="authAccountId"
          :base-url="baseUrl"
          legacy-api-key=""
          :oauth-supported="true"
          :busy="false"
          :status="status"
          error=""
          :login-link="null"
          @activate="onActivate"
          @status="onStatus"
        />
      `,
    })
    app.mount(root)
    try {
      // Initially OAuth account is active; exactly one active badge across all 4 rows
      expect(root.querySelectorAll('[data-state="active"]').length).toBe(1)
      expect(root.querySelector('[data-account-id="oauth1111111"] [data-state="active"]')).not.toBeNull()
      expect(root.querySelectorAll('[data-action="activate"]').length).toBe(3)

      // Activate Official API Key
      root.querySelector<HTMLButtonElement>('[data-account-id="offkey222222"] [data-action="activate"]')!.click()
      await nextTick()
      expect(activations[0]).toEqual({
        kind: 'api_key',
        accountId: 'offkey222222',
        authProvider: 'openai',
        baseUrl: 'https://api.openai.com/v1',
      })
      expect(root.querySelectorAll('[data-state="active"]').length).toBe(1)
      expect(root.querySelector('[data-account-id="offkey222222"] [data-state="active"]')).not.toBeNull()

      // Activate Custom Endpoint Key 2
      root.querySelector<HTMLButtonElement>('[data-account-id="custk4444444"] [data-action="activate"]')!.click()
      await nextTick()
      expect(activations[1]).toEqual({
        kind: 'api_key',
        accountId: 'custk4444444',
        authProvider: 'openai',
        baseUrl: 'https://openrouter.ai/api/v1',
      })
      expect(root.querySelectorAll('[data-state="active"]').length).toBe(1)
      expect(root.querySelector('[data-account-id="custk4444444"] [data-state="active"]')).not.toBeNull()

      // Add a new custom endpoint and key under it
      const withNewEp: CodexAuthStatus = {
        ...status.value,
        customEndpoints: [
          ...(status.value.customEndpoints ?? []),
          { id: 'ep2222222222', baseUrl: 'https://proxy.example.test/v1', label: 'My Proxy' },
        ],
      }
      api.addProviderCustomEndpoint.mockResolvedValueOnce(withNewEp)
      root.querySelector<HTMLButtonElement>('[data-action="add-custom-endpoint"]')!.click()
      await nextTick()
      const epForm = root.querySelector<HTMLFormElement>('[data-form="add-custom-endpoint"]')!
      const epInputs = epForm.querySelectorAll<HTMLInputElement>('input')
      epInputs[0]!.value = 'https://proxy.example.test/v1'
      epInputs[0]!.dispatchEvent(new Event('input'))
      epInputs[1]!.value = 'My Proxy'
      epInputs[1]!.dispatchEvent(new Event('input'))
      epForm.dispatchEvent(new Event('submit', { cancelable: true }))
      await Promise.resolve()
      await nextTick()
      expect(api.addProviderCustomEndpoint).toHaveBeenCalledWith('openai', {
        baseUrl: 'https://proxy.example.test/v1',
        label: 'My Proxy',
      })

      const withNewKey: CodexAuthStatus = {
        ...withNewEp,
        accounts: [
          ...(withNewEp.accounts ?? []),
          { id: 'custk5555555', alias: 'Proxy Key', identity: 'Proxy Key', kind: 'api_key', endpointId: 'ep2222222222', baseUrl: 'https://proxy.example.test/v1', active: false, needsReauth: false },
        ],
      }
      api.addProviderApiKeyAccount.mockResolvedValueOnce(withNewKey)
      root.querySelector<HTMLButtonElement>('[data-endpoint-id="ep2222222222"] [data-action="add-endpoint-key"]')!.click()
      await nextTick()
      const keyForm = root.querySelector<HTMLFormElement>('[data-form="add-endpoint-key"]')!
      const keyInputs = keyForm.querySelectorAll<HTMLInputElement>('input')
      keyInputs[0]!.value = 'Proxy Key'
      keyInputs[0]!.dispatchEvent(new Event('input'))
      keyInputs[1]!.value = 'sk-proxy-test'
      keyInputs[1]!.dispatchEvent(new Event('input'))
      keyForm.dispatchEvent(new Event('submit', { cancelable: true }))
      await Promise.resolve()
      await nextTick()
      expect(api.addProviderApiKeyAccount).toHaveBeenCalledWith('openai', {
        apiKey: 'sk-proxy-test',
        alias: 'Proxy Key',
        identity: 'Proxy Key',
        endpointId: 'ep2222222222',
        activate: false,
      })
      expect(root.querySelector('[data-account-id="custk5555555"] [data-action="activate"]')).not.toBeNull()
    } finally {
      app.unmount()
    }
  })

  it('removes top-right OAuth toggle button and switches provider config directly via Activate', async () => {
    const data = ref<Record<string, unknown>>({
      providers: {
        MyOpenAI: {
          type: 'openai',
          model: ['gpt-5.4'],
          supportmode: ['chat'],
          private: false,
          authMode: 'api_key',
          baseUrl: 'https://legacy.example.test/v1',
          apiKey: 'LegacyAlias',
        },
      },
      providerOrder: ['MyOpenAI'],
    })

    const root = document.createElement('div')
    const app = createApp({
      components: { ModelProviderSettingsForm },
      setup() {
        return {
          data,
          onUpdate(next: Record<string, unknown>) {
            data.value = next
          },
        }
      },
      template: '<ModelProviderSettingsForm :data="data" @update:data="onUpdate" />',
    })
    app.mount(root)
    try {
      await Promise.resolve()
      await nextTick()
      await Promise.resolve()
      await nextTick()

      // Top-right OAuth button is gone
      expect(root.querySelector('.oauth-button')).toBeNull()

      // Activate Official OAuth account
      root.querySelector<HTMLButtonElement>('[data-account-id="oauth1111111"] [data-action="activate"]')!.click()
      await nextTick()
      const afterOAuth = (data.value.providers as Record<string, Record<string, unknown>>).MyOpenAI!
      expect(afterOAuth.authMode).toBe('codex')
      expect(afterOAuth.authProvider).toBe('openai')
      expect(afterOAuth.authAccountId).toBe('oauth1111111')
      expect(afterOAuth.baseUrl).toBe('https://chatgpt.com/backend-api/codex')
      expect(afterOAuth.responsesApi).toBe(true)
      expect('apiKey' in afterOAuth).toBe(false)

      // Activate Custom Endpoint Key
      root.querySelector<HTMLButtonElement>('[data-account-id="custk3333333"] [data-action="activate"]')!.click()
      await nextTick()
      const afterCustom = (data.value.providers as Record<string, Record<string, unknown>>).MyOpenAI!
      expect(afterCustom.authMode).toBe('api_key')
      expect(afterCustom.authProvider).toBe('openai')
      expect(afterCustom.authAccountId).toBe('custk3333333')
      expect(afterCustom.baseUrl).toBe('https://openrouter.ai/api/v1')
      expect('apiKey' in afterCustom).toBe(false)
    } finally {
      app.unmount()
    }
  })

  it('renders unified official + custom endpoints inside LocalNativeAccountDetail (OpenAI Codex) with mutually exclusive Activate', async () => {
    const localAccount = {
      id: 'codex',
      label: 'OpenAI Codex',
      cliInstalled: true,
      loggedIn: true,
      account: 'owner@example.test',
      plan: 'pro',
      authMode: 'chatgpt_oauth',
      expiresAt: null,
      expired: false,
      sourcePath: '~/.codex/auth.json',
      details: [],
      error: null,
      supportsUsage: false,
      supportsCodexSync: true,
      checkedAt: 0,
    }
    nativeApi.getLocalNativeAccount.mockResolvedValue(localAccount)
    const initial = buildStatus()
    api.getProviderAuthStatus.mockResolvedValueOnce(initial)

    const activatedCustom: CodexAuthStatus = {
      ...initial,
      activeAccountId: 'custk3333333',
      accounts: initial.accounts!.map(a => ({ ...a, active: a.id === 'custk3333333' })),
    }
    api.activateProviderAccount.mockResolvedValueOnce(activatedCustom)
    nativeApi.applyLocalCliAccount.mockResolvedValueOnce({
      accountId: 'oauth1111111',
      status: initial,
      localAccount,
    })

    const root = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'codex' })
    app.mount(root)
    try {
      await Promise.resolve()
      await nextTick()
      await Promise.resolve()
      await nextTick()

      // Both official section and custom endpoints section exist inside OpenAI Codex detail page
      expect(root.querySelector('.official-credentials-section')).not.toBeNull()
      expect(root.querySelector('.custom-endpoints-section')).not.toBeNull()
      expect(root.querySelectorAll('[data-state="active"]').length).toBe(1)
      expect(root.querySelector('[data-account-id="oauth1111111"] [data-state="active"]')).not.toBeNull()

      // Activate Custom Endpoint Key inside OpenAI Codex pool
      root.querySelector<HTMLButtonElement>('[data-account-id="custk3333333"] [data-action="activate"]')!.click()
      await new Promise(resolve => setTimeout(resolve, 0))
      await nextTick()
      expect(api.activateProviderAccount).toHaveBeenCalledWith('openai', 'custk3333333')
      expect(root.querySelectorAll('[data-state="active"]').length).toBe(1)
      expect(root.querySelector('[data-account-id="custk3333333"] [data-state="active"]')).not.toBeNull()

      // Activate OAuth account back (applies to local Codex CLI)
      root.querySelector<HTMLButtonElement>('[data-account-id="oauth1111111"] [data-action="activate"]')!.click()
      await new Promise(resolve => setTimeout(resolve, 0))
      await nextTick()
      expect(nativeApi.applyLocalCliAccount).toHaveBeenCalledWith('codex', 'oauth1111111')
      expect(root.querySelectorAll('[data-state="active"]').length).toBe(1)
      expect(root.querySelector('[data-account-id="oauth1111111"] [data-state="active"]')).not.toBeNull()
    } finally {
      app.unmount()
    }
  })

  it('groups official and custom providers in ProviderSelect and shows official labels', async () => {
    const selected = ref('GPT_GSL')
    const root = document.createElement('div')
    const app = createApp({
      components: { ProviderSelect },
      setup() {
        return {
          selected,
          providers: [
            { id: 'official:openai', label: 'OpenAI Codex', official: true, description: '官方 OAuth · owner@example.test', supportmode: ['chat'] },
            { id: 'GPT_GSL', supportmode: ['chat'] },
          ],
          onChange(next: string) {
            selected.value = next
          },
        }
      },
      template: '<ProviderSelect :model-value="selected" :providers="providers" @change="onChange" />',
    })
    app.mount(root)
    try {
      root.querySelector<HTMLButtonElement>('.provider-select__trigger')!.click()
      await nextTick()
      const groups = Array.from(root.querySelectorAll('.provider-select__group-title'), el => el.textContent?.trim())
      expect(groups.length).toBe(2)
      const officialOption = root.querySelector<HTMLButtonElement>('.provider-select__option--official')!
      expect(officialOption.textContent).toContain('OpenAI Codex')
      expect(officialOption.textContent).toContain('owner@example.test')
      officialOption.click()
      await nextTick()
      expect(selected.value).toBe('official:openai')
      expect(root.querySelector('.provider-select__trigger')!.textContent).toContain('OpenAI Codex')
    } finally {
      app.unmount()
    }
  })

  it.each(['antigravity', 'workbuddy_cli'])('renders custom endpoints section for %s without unsupported local CLI sync buttons', async (accountId) => {
    nativeApi.getLocalNativeAccount.mockResolvedValue({
      id: accountId,
      label: accountId,
      cliInstalled: true,
      loggedIn: true,
      account: null,
      plan: null,
      authMode: null,
      expiresAt: null,
      expired: false,
      sourcePath: null,
      details: [],
      error: null,
      supportsUsage: false,
      supportsCodexSync: false,
      checkedAt: 0,
    })
    api.getProviderAuthStatus.mockResolvedValue({
      provider: accountId,
      authorized: false,
      email: '',
      planType: '',
      accountIdSuffix: '',
      expiresAt: '',
      needsRefresh: false,
      authPath: '',
      error: '',
      accounts: [],
      customEndpoints: [],
    })
    const root = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId })
    app.mount(root)
    try {
      await new Promise(resolve => setTimeout(resolve, 0))
      await nextTick()
      expect(root.querySelector('.official-credentials-section')).not.toBeNull()
      expect(root.querySelector('.custom-endpoints-section')).not.toBeNull()
      expect(root.querySelector('[data-action="add-custom-endpoint"]')).not.toBeNull()
      expect(root.querySelector('[data-action="sync-local"]')).toBeNull()
      expect(root.querySelector('[data-action="import-local"]')).toBeNull()
    } finally {
      app.unmount()
    }
  })
})

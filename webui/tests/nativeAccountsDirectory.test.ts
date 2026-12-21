// @vitest-environment happy-dom
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { createApp, h, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ModelProviderDirectory from '../src/components/settings/ModelProviderDirectory.vue'
import LocalNativeAccountDetail from '../src/components/settings/LocalNativeAccountDetail.vue'
import ProviderAuthFields from '../src/components/settings/ProviderAuthFields.vue'
import { BUILTIN_NATIVE_ACCOUNTS, findNativeAccountForOAuthProvider } from '../src/nativeAccountApi'

const apiMocks = vi.hoisted(() => ({
  requestApiJson: vi.fn(),
  getProviderAuthStatus: vi.fn(),
  startProviderLogin: vi.fn(),
  submitProviderLoginCode: vi.fn(),
  activateProviderAccount: vi.fn(),
  addProviderApiKeyAccount: vi.fn(),
  deleteProviderAccount: vi.fn(),
  checkHarness: vi.fn(),
  operateHarness: vi.fn(),
  getHarnessJob: vi.fn(),
  listHarnessProcesses: vi.fn(),
  controlHarnessProcess: vi.fn(),
  listHarnessPlugins: vi.fn(),
  operateHarnessPlugin: vi.fn(),
  launchHarnessTerminal: vi.fn(),
}))

vi.mock('../src/api', () => ({
  getActiveApiBase: () => '',
  requestApiJson: apiMocks.requestApiJson,
}))
vi.mock('../src/harnessApi', () => ({
  checkHarness: apiMocks.checkHarness,
  operateHarness: apiMocks.operateHarness,
  getHarnessJob: apiMocks.getHarnessJob,
  listHarnessProcesses: apiMocks.listHarnessProcesses,
  controlHarnessProcess: apiMocks.controlHarnessProcess,
  listHarnessPlugins: apiMocks.listHarnessPlugins,
  operateHarnessPlugin: apiMocks.operateHarnessPlugin,
  launchHarnessTerminal: apiMocks.launchHarnessTerminal,
}))
vi.mock('../src/settingsApi', () => ({
  getProviderAuthStatus: apiMocks.getProviderAuthStatus,
  startProviderLogin: apiMocks.startProviderLogin,
  submitProviderLoginCode: apiMocks.submitProviderLoginCode,
  activateProviderAccount: apiMocks.activateProviderAccount,
  addProviderApiKeyAccount: apiMocks.addProviderApiKeyAccount,
  deleteProviderAccount: apiMocks.deleteProviderAccount,
}))
vi.mock('../src/components/settings/CodexAccountQuota.vue', () => ({
  default: { props: ['accountId'], render() { return null } },
}))
vi.mock('../src/i18n', () => ({
  t: (key: string, params?: Record<string, unknown>) =>
    params ? `${key}:${JSON.stringify(params)}` : key,
}))

async function settle() {
  for (let i = 0; i < 6; i++) {
    await Promise.resolve()
    await nextTick()
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMocks.checkHarness.mockResolvedValue({
    id: 'codex',
    name: 'Codex',
    node_type: 'codex_node',
    package: '@openai/codex',
    executable: 'codex',
    transport: 'app-server',
    homepage: 'https://github.com/openai/codex',
    session_support: 'persistent',
    installation: 'npm',
    status: 'missing',
    source: 'none',
    version: '',
    installed_version: '',
    latest_version: '',
    update_status: 'unchecked',
    update_error: '',
    executable_path: '',
    error: '',
    can_uninstall: false,
    can_upgrade: false,
    upgrade_error: '',
  })
  apiMocks.listHarnessProcesses.mockResolvedValue({ processes: [] })
})

describe('Unified accounts and local CLI inspection in ModelProvider settings', () => {
  it('removes legacy AntigravityNativeAccount coupling from ProviderAuthFields', () => {
    const source = readFileSync(resolve(process.cwd(), 'src/components/settings/ProviderAuthFields.vue'), 'utf8')
    expect(source).not.toContain('AntigravityNativeAccount')
    expect(source).not.toContain('focusNativeAccounts')
  })

  it('maps supported OAuth providers to their unified account directory entries', () => {
    expect(findNativeAccountForOAuthProvider('openai')?.id).toBe('codex')
    expect(findNativeAccountForOAuthProvider('anthropic')?.id).toBe('claude')
    expect(findNativeAccountForOAuthProvider('kimi')?.id).toBe('kimi_cli')
    expect(findNativeAccountForOAuthProvider('deepseek')?.id).toBe('deepseek_harness')
    expect(findNativeAccountForOAuthProvider('doubao')?.id).toBe('ark_cli')
    expect(findNativeAccountForOAuthProvider('xai')).toBeUndefined()
  })

  it('shows built-in accounts section in ModelProviderDirectory and emits select-native', async () => {
    const selectedNative: string[] = []
    const el = document.createElement('div')
    const app = createApp({
      render: () => h(ModelProviderDirectory, {
        entries: [{ id: 'my-openai', summary: 'openai' }],
        selectedId: 'my-openai',
        nativeEntries: [...BUILTIN_NATIVE_ACCOUNTS],
        selectedNativeId: '',
        'onSelect-native': (id: string) => selectedNative.push(id),
      }),
    })
    app.mount(el)
    await nextTick()

    const nativeRows = Array.from(el.querySelectorAll('[data-native-account-id]'))
    expect(nativeRows.map(row => row.getAttribute('data-native-account-id'))).toEqual([
      'antigravity',
      'codex',
      'claude',
      'gemini_cli',
      'qwen_code',
      'kimi_cli',
      'deepseek_harness',
      'ark_cli',
      'doubao_cli',
      'workbuddy_cli',
    ])
    expect(el.textContent).toContain('GoogleAntigravity')

    const agyButton = nativeRows[0]!.querySelector('button')!
    agyButton.click()
    await nextTick()
    expect(selectedNative).toEqual(['antigravity'])
    app.unmount()
  })

  it('manages the native Codex CLI and ACP adapter independently', async () => {
    apiMocks.getProviderAuthStatus.mockResolvedValue({ accounts: [] })
    apiMocks.requestApiJson.mockResolvedValue({ id: 'codex', details: [] })
    apiMocks.checkHarness.mockImplementation(async (id: string) => {
      if (id === 'codex') return { id, name: 'Codex', package: '@openai/codex', status: 'ready', source: 'managed', version: '1.2.3' }
      if (id === 'codex_acp') return { id, name: 'Codex ACP adapter', package: '@agentclientprotocol/codex-acp', status: 'missing', source: 'none' }
      throw new Error(`Unexpected harness ${id}`)
    })
    apiMocks.operateHarness.mockResolvedValue({ id: 'adapter-job', harness_id: 'codex_acp', action: 'install', status: 'running' })
    const el = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'codex' })
    app.mount(el)
    try {
      await settle()
      const cards = el.querySelectorAll('.account-cli-manager')
      expect(cards).toHaveLength(2)
      const native = cards[0]!, adapter = cards[1]!
      expect(native.textContent).toContain('settingsDetail.codexNativeCli')
      expect(native.textContent).toContain('1.2.3')
      expect(adapter.textContent).toContain('settingsDetail.codexAcpAdapter')
      expect(adapter.textContent).toContain('harness.status.missing')
      const install = Array.from(adapter.querySelectorAll('button')).find(b => b.textContent?.trim() === 'harness.install')
      expect(install).toBeDefined()
      install!.click()
      await settle()
      expect(apiMocks.operateHarness).toHaveBeenCalledExactlyOnceWith('codex_acp', 'install')
      expect(adapter.textContent).toContain('harness.running')
      expect(native.textContent).toContain('harness.status.ready')
    } finally {
      app.unmount()
    }
  })

  it('shows AgentPark OpenAI OAuth accounts under OpenAI Codex even when local auth.json is absent', async () => {
    const openaiStatus = {
      authorized: true,
      email: 'sample@example.com',
      planType: 'pro',
      accountIdSuffix: 'abcdef',
      expiresAt: '',
      needsRefresh: false,
      authPath: '.auth/openai',
      activeAccountId: '222222222222',
      accounts: [
        { id: '111111111111', alias: '', identity: 'gpt1@example.com', kind: 'oauth', active: false, needsReauth: false },
        { id: '222222222222', alias: '', identity: 'sample@example.com', kind: 'oauth', active: true, needsReauth: false },
      ],
      error: '',
    }
    const updatedStatus = {
      ...openaiStatus,
      activeAccountId: '111111111111',
      accounts: openaiStatus.accounts.map(a => ({ ...a, active: a.id === '111111111111' })),
    }
    apiMocks.getProviderAuthStatus.mockResolvedValue(openaiStatus)
    apiMocks.requestApiJson
      .mockResolvedValueOnce({
        id: 'codex',
        label: 'OpenAI Codex',
        cliInstalled: true,
        loggedIn: false,
        account: null,
        plan: null,
        authMode: null,
        expiresAt: null,
        expired: false,
        sourcePath: 'C:/Users/demo/.codex/auth.json',
        details: [],
        error: null,
        supportsUsage: false,
        supportsCodexSync: true,
        checkedAt: 1700000000,
      })
      .mockResolvedValueOnce({
        accountId: '111111111111',
        targetPath: 'C:/Users/demo/.codex/auth.json',
        status: updatedStatus,
        localAccount: {
          id: 'codex',
          label: 'OpenAI Codex',
          cliInstalled: true,
          loggedIn: true,
          account: 'gpt1@example.com',
          plan: 'pro',
          authMode: 'chatgpt_oauth',
          expiresAt: null,
          expired: false,
          sourcePath: 'C:/Users/demo/.codex/auth.json',
          details: [],
          error: null,
          supportsUsage: true,
          supportsCodexSync: true,
          checkedAt: 1700000010,
        },
      })

    const el = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'codex' })
    app.mount(el)
    await settle()

    expect(apiMocks.getProviderAuthStatus).toHaveBeenCalledWith('openai')
    expect(el.textContent).toContain('gpt1@example.com')
    expect(el.textContent).toContain('sample@example.com')
    expect(el.textContent).not.toContain('settingsDetail.nativeQueryUsage')
    expect(el.textContent).toContain('settingsDetail.writeCurrentToLocalCli')

    const setDefaultBtn = Array.from(el.querySelectorAll('button')).find(
      b => b.textContent?.trim() === 'settingsDetail.setDefaultAndApplyLocal',
    )
    expect(setDefaultBtn).toBeDefined()
    setDefaultBtn!.click()
    await settle()

    const applyCall = apiMocks.requestApiJson.mock.calls.at(-1)
    expect(applyCall?.[1]).toBe('/api/harness-auth/local-accounts/codex/apply')
    expect(JSON.parse(applyCall?.[2]?.body as string)).toEqual({ accountId: '111111111111' })
    expect(el.textContent).toContain('settingsDetail.nativeQueryUsage')
    expect(el.textContent).toContain('settingsDetail.appliedToLocalCli')
    app.unmount()
  })

  it('supports unified import, sync, and apply write-back for non-Codex CLIs such as Claude and Gemini CLI', async () => {
    const claudeStatus = {
      authorized: true,
      email: 'alice@example.com',
      planType: '',
      accountIdSuffix: '',
      expiresAt: '',
      needsRefresh: false,
      authPath: '.auth/anthropic',
      activeAccountId: 'aaaaaaaaaaaa',
      accounts: [
        { id: 'aaaaaaaaaaaa', alias: 'alice@example.com', identity: 'uuid-a', kind: 'oauth', active: true, needsReauth: false },
        { id: 'bbbbbbbbbbbb', alias: 'bob@example.com', identity: 'uuid-b', kind: 'oauth', active: false, needsReauth: false },
      ],
      error: '',
    }
    const afterApply = {
      ...claudeStatus,
      activeAccountId: 'bbbbbbbbbbbb',
      accounts: claudeStatus.accounts.map(a => ({ ...a, active: a.id === 'bbbbbbbbbbbb' })),
    }
    apiMocks.getProviderAuthStatus.mockResolvedValue(claudeStatus)
    apiMocks.requestApiJson
      .mockResolvedValueOnce({
        id: 'claude',
        label: 'Claude Code',
        cliInstalled: true,
        loggedIn: true,
        account: 'alice@example.com',
        plan: 'max',
        authMode: 'oauth',
        expiresAt: null,
        expired: false,
        sourcePath: 'C:/Users/demo/.claude/.credentials.json',
        details: [],
        error: null,
        supportsUsage: false,
        supportsCodexSync: false,
        checkedAt: 1700000000,
      })
      .mockResolvedValueOnce({
        accountId: 'bbbbbbbbbbbb',
        targetPath: 'C:/Users/demo/.claude/.credentials.json',
        status: afterApply,
        localAccount: {
          id: 'claude',
          label: 'Claude Code',
          cliInstalled: true,
          loggedIn: true,
          account: 'bob@example.com',
          plan: 'max',
          authMode: 'oauth',
          expiresAt: null,
          expired: false,
          sourcePath: 'C:/Users/demo/.claude/.credentials.json',
          details: [],
          error: null,
          supportsUsage: false,
          supportsCodexSync: false,
          checkedAt: 1700000010,
        },
      })

    const el = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'claude' })
    app.mount(el)
    await settle()

    expect(apiMocks.getProviderAuthStatus).toHaveBeenCalledWith('anthropic')
    expect(el.textContent).toContain('settingsDetail.syncLocalCli')
    expect(el.textContent).toContain('settingsDetail.importLocalCli')
    expect(el.textContent).toContain('bob@example.com')

    const applyBtn = Array.from(el.querySelectorAll('button')).find(
      b => b.textContent?.trim() === 'settingsDetail.setDefaultAndApplyLocal',
    )
    expect(applyBtn).toBeDefined()
    applyBtn!.click()
    await settle()

    const applyCall = apiMocks.requestApiJson.mock.calls.at(-1)
    expect(applyCall?.[1]).toBe('/api/harness-auth/local-accounts/claude/apply')
    expect(JSON.parse(applyCall?.[2]?.body as string)).toEqual({ accountId: 'bbbbbbbbbbbb' })
    expect(el.textContent).toContain('settingsDetail.appliedToLocalCli')
    app.unmount()
  })

  it('renders Codex local account status and queries local quota on demand when signed in locally', async () => {
    apiMocks.getProviderAuthStatus.mockResolvedValue({
      authorized: false,
      email: '',
      planType: '',
      accountIdSuffix: '',
      expiresAt: '',
      needsRefresh: false,
      authPath: '.auth/openai',
      activeAccountId: '',
      accounts: [],
      error: '',
    })
    apiMocks.requestApiJson
      .mockResolvedValueOnce({
        id: 'codex',
        label: 'OpenAI Codex',
        cliInstalled: true,
        loggedIn: true,
        account: 'dev@example.com',
        plan: 'pro',
        authMode: 'chatgpt_oauth',
        expiresAt: null,
        expired: false,
        sourcePath: 'C:/Users/demo/.codex/auth.json',
        details: [{ label: 'Account ID', value: '...12345678' }],
        error: null,
        supportsUsage: true,
        supportsCodexSync: true,
        checkedAt: 1700000000,
      })
      .mockResolvedValueOnce({
        windows: [{ id: 'primary_window', remainingPercent: 91, windowSeconds: 18000, resetsAt: null }],
        checkedAt: 1700000005,
      })

    const el = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'codex' })
    app.mount(el)
    await settle()

    expect(el.textContent).toContain('dev@example.com')
    expect(el.textContent).toContain('pro')

    const queryBtn = Array.from(el.querySelectorAll('button')).find(
      b => b.textContent?.trim() === 'settingsDetail.nativeQueryUsage',
    )
    expect(queryBtn).toBeDefined()
    queryBtn!.click()
    await settle()

    expect(apiMocks.requestApiJson.mock.calls.at(-1)?.[1]).toBe('/api/harness-auth/local-accounts/codex/quota')
    expect(el.textContent).toContain('91%')
    app.unmount()
  })

  it('renders compact OAuth binding selector on ProviderAuthFields and jumps to Accounts for management', async () => {
    const boundAccounts: string[] = []
    const managedTargets: string[] = []
    const status = {
      authorized: true,
      email: 'sample@example.com',
      planType: 'pro',
      accountIdSuffix: 'abcdef',
      expiresAt: '',
      needsRefresh: false,
      authPath: '.auth/openai',
      activeAccountId: '222222222222',
      accounts: [
        { id: '111111111111', alias: '', identity: 'gpt1@example.com', kind: 'oauth', active: false, needsReauth: false },
        { id: '222222222222', alias: '', identity: 'sample@example.com', kind: 'oauth', active: true, needsReauth: false },
      ],
      error: '',
    }

    const el = document.createElement('div')
    const app = createApp({
      render: () => h(ProviderAuthFields, {
        providerType: 'openai',
        providerAuthId: 'openai',
        authMode: 'codex',
        authAccountId: '',
        oauthSupported: true,
        baseUrl: 'https://chatgpt.com/backend-api/codex',
        apiKey: '',
        xApiKey: '',
        speechAccessKeyId: '',
        speechSecretAccessKey: '',
        rtcAppId: '',
        showDoubaoSpeechAuth: false,
        busy: false,
        status,
        error: '',
        loginLink: null,
        onAccount: (id: string) => boundAccounts.push(id),
        'onManage-accounts': (target: string) => managedTargets.push(target),
      }),
    })
    app.mount(el)
    await settle()

    expect(el.querySelector('.oauth-binding')).not.toBeNull()
    expect(el.querySelector('.oauth-account-list')).toBeNull()

    const bindingSelect = el.querySelector('.oauth-binding select') as HTMLSelectElement
    expect(bindingSelect).not.toBeNull()
    expect(Array.from(bindingSelect.options, o => o.value)).toEqual(['', '111111111111', '222222222222'])
    bindingSelect.value = '111111111111'
    bindingSelect.dispatchEvent(new Event('change'))
    await nextTick()
    expect(boundAccounts).toEqual(['111111111111'])

    const manageBtn = el.querySelector('.oauth-binding button') as HTMLButtonElement
    manageBtn.click()
    await nextTick()
    expect(managedTargets).toEqual(['codex'])
    app.unmount()
  })

  it('shows local CLI login launcher button for doubao_cli and invokes /login endpoint', async () => {
    const emptyStatus = {
      authorized: false,
      email: '',
      planType: '',
      accountIdSuffix: '',
      expiresAt: '',
      needsRefresh: false,
      authPath: '.auth/doubao-cli',
      activeAccountId: '',
      accounts: [],
      error: '',
    }
    const localAccount = {
      id: 'doubao_cli',
      label: '豆包 CLI',
      cliInstalled: true,
      loggedIn: false,
      account: null,
      plan: null,
      authMode: null,
      expiresAt: null,
      expired: false,
      sourcePath: 'C:/Users/demo/.doubao',
      details: [],
      error: null,
      supportsUsage: false,
      supportsCodexSync: false,
      checkedAt: 1700000000,
    }
    apiMocks.getProviderAuthStatus.mockResolvedValue(emptyStatus)
    apiMocks.requestApiJson
      .mockResolvedValueOnce(localAccount)
      .mockResolvedValueOnce({
        started: true,
        running: true,
        message: '已打开豆包 CLI 登录窗口',
        status: emptyStatus,
        localAccount,
      })

    const el = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'doubao_cli' })
    app.mount(el)
    await settle()

    expect(apiMocks.getProviderAuthStatus).toHaveBeenCalledWith('doubao-cli')
    const loginBtn = Array.from(el.querySelectorAll('button')).find(
      b => b.textContent?.trim() === 'settingsDetail.launchLocalCliLogin',
    )
    expect(loginBtn).toBeDefined()
    loginBtn!.click()
    await settle()

    expect(apiMocks.requestApiJson.mock.calls.at(-1)?.[1]).toBe('/api/harness-auth/local-accounts/doubao_cli/login')
    expect(el.textContent).toContain('已打开豆包 CLI 登录窗口')
    app.unmount()
  })

  it('uses WorkBuddy CLI sign-in and checks ACP readiness without opening an OAuth account pool', async () => {
    const localAccount = {
      id: 'workbuddy_cli', label: 'WorkBuddy Code CLI', cliInstalled: true, loggedIn: false,
      account: null, plan: null, authMode: null, expiresAt: null, expired: false, sourcePath: null,
      details: [], error: null, supportsUsage: false, supportsCodexSync: false, checkedAt: 1700000000,
    }
    apiMocks.requestApiJson
      .mockResolvedValueOnce(localAccount)
      .mockResolvedValueOnce({ kind: 'manual', command: 'cd /tmp/workspace && codebuddy' })
      .mockResolvedValueOnce({ ...localAccount, loggedIn: true })

    const el = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'workbuddy_cli' })
    app.mount(el)
    await settle()
    expect(el.textContent).toContain('settingsDetail.workbuddyAcpAuthRequired')
    const button = (key: string) => Array.from(el.querySelectorAll('button')).find(
      b => b.textContent?.trim() === `settingsDetail.${key}`,
    )!
    button('workbuddyOpenLogin').click()
    await settle()
    expect(apiMocks.requestApiJson.mock.calls.at(-1)?.[1]).toBe('/api/harness-auth/local-accounts/workbuddy_cli/login')
    expect(el.textContent).toContain('cd /tmp/workspace && codebuddy')
    expect(el.textContent).toContain('settingsDetail.workbuddyAcpAuthRequired')
    button('agyRefresh').click()
    await settle()
    expect(el.textContent).toContain('settingsDetail.workbuddyAcpReady')
    expect(el.textContent).not.toContain('cd /tmp/workspace && codebuddy')
    expect(apiMocks.getProviderAuthStatus).not.toHaveBeenCalled()
    app.unmount()
  })

  it('refreshes both saved OAuth accounts and local CLI status when clicking Refresh account', async () => {
    const beforeOAuth = {
      authorized: false,
      email: '',
      planType: '',
      accountIdSuffix: '',
      expiresAt: '',
      needsRefresh: false,
      authPath: '.auth/doubao',
      activeAccountId: '',
      accounts: [],
      error: '',
    }
    const afterOAuth = {
      ...beforeOAuth,
      authorized: true,
      activeAccountId: 'b421a4c293c4',
      accounts: [
        { id: 'b421a4c293c4', alias: 'FireChicken', identity: 'trn:iam::2102879424:root', kind: 'oauth', active: true, needsReauth: false },
      ],
    }
    const localAccount = {
      id: 'ark_cli',
      label: '火山方舟 Ark',
      cliInstalled: false,
      loggedIn: false,
      account: null,
      plan: null,
      authMode: null,
      expiresAt: null,
      expired: false,
      sourcePath: 'C:/Users/demo/.arkcli',
      details: [],
      error: null,
      supportsUsage: false,
      supportsCodexSync: false,
      checkedAt: 1700000000,
    }
    apiMocks.getProviderAuthStatus
      .mockResolvedValueOnce(beforeOAuth)
      .mockResolvedValueOnce(afterOAuth)
    apiMocks.requestApiJson.mockResolvedValue(localAccount)

    const el = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'ark_cli' })
    app.mount(el)
    await settle()

    expect(el.textContent).not.toContain('FireChicken')
    const refreshBtn = Array.from(el.querySelectorAll('button')).find(
      b => b.textContent?.trim() === 'settingsDetail.agyRefresh',
    )
    expect(refreshBtn).toBeDefined()
    refreshBtn!.click()
    await settle()

    expect(apiMocks.getProviderAuthStatus).toHaveBeenCalledTimes(2)
    expect(el.textContent).toContain('FireChicken')
    app.unmount()
  })

  it('displays CLI install/upgrade/uninstall management inside LocalNativeAccountDetail and installs managed CLI', async () => {
    apiMocks.getProviderAuthStatus.mockResolvedValue({
      authorized: false,
      email: '',
      planType: '',
      accountIdSuffix: '',
      expiresAt: '',
      needsRefresh: false,
      authPath: '.auth/doubao',
      activeAccountId: '',
      accounts: [],
      error: '',
    })
    apiMocks.requestApiJson.mockResolvedValue({
      id: 'ark_cli',
      label: '火山方舟 Ark',
      cliInstalled: false,
      loggedIn: false,
      account: null,
      plan: null,
      authMode: null,
      expiresAt: null,
      expired: false,
      sourcePath: 'C:/Users/demo/.arkcli',
      details: [],
      error: null,
      supportsUsage: false,
      supportsCodexSync: false,
      checkedAt: 1700000000,
    })
    apiMocks.checkHarness.mockResolvedValue({
      id: 'ark_cli',
      name: '火山方舟 Ark CLI',
      node_type: 'provider_account_cli',
      package: '@volcengine/ark-cli',
      executable: 'arkcli',
      transport: 'cli',
      homepage: 'https://github.com/volcengine/ark-cli',
      session_support: 'none',
      installation: 'npm',
      status: 'missing',
      source: 'none',
      version: '',
      installed_version: '',
      latest_version: '',
      update_status: 'unchecked',
      update_error: '',
      executable_path: '',
      error: '',
      can_uninstall: false,
      can_upgrade: false,
      upgrade_error: '',
    })
    apiMocks.operateHarness.mockResolvedValue({
      id: 'job-ark-1',
      harness_id: 'ark_cli',
      action: 'install',
      status: 'running',
      error: '',
      output: '',
    })

    const el = document.createElement('div')
    const app = createApp(LocalNativeAccountDetail, { accountId: 'ark_cli' })
    app.mount(el)
    await settle()

    expect(apiMocks.checkHarness).toHaveBeenCalledWith('ark_cli')
    expect(el.textContent).toContain('@volcengine/ark-cli')
    const installBtn = Array.from(el.querySelectorAll('button')).find(
      b => b.textContent?.trim() === 'harness.install',
    )
    expect(installBtn).toBeDefined()
    installBtn!.click()
    await settle()

    expect(apiMocks.operateHarness).toHaveBeenCalledWith('ark_cli', 'install')
    app.unmount()
  })
})

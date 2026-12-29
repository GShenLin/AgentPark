// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createApp, h, nextTick, ref, type App } from 'vue'
import NodeConfigFields from '../src/components/agent-board/NodeConfigFields.vue'
import { setLocale, useI18n } from '../src/i18n'

const settingsApiMocks = vi.hoisted(() => ({
  startProviderModelDiscovery: vi.fn(),
  getProviderLimitTestJob: vi.fn(),
  startProviderLimitTests: vi.fn(),
}))

const apiMocks = vi.hoisted(() => ({
  listProviders: vi.fn(),
  listPromptFiles: vi.fn(),
  loadPromptFile: vi.fn(),
  savePromptFile: vi.fn(),
}))

vi.mock('../src/settingsApi', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/settingsApi')>()),
  ...settingsApiMocks,
}))
vi.mock('../src/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/api')>()),
  ...apiMocks,
}))

const originalLocale = useI18n().locale.value
let app: App | undefined
let root: HTMLDivElement

beforeEach(() => {
  setLocale('zh-CN')
  root = document.createElement('div')
  document.body.appendChild(root)
})

afterEach(() => {
  app?.unmount()
  app = undefined
  root.remove()
  setLocale(originalLocale)
  vi.resetAllMocks()
})

test('agent node model field provides inline refresh button using unified model discovery', async () => {
  const refreshedProviders = [
    {
      id: 'official:openai',
      label: 'OpenAI Codex',
      official: true,
      type: 'openai',
      model: 'gpt-6.3-astra',
      models: ['gpt-6.3-astra', 'gpt-6.2-sol', 'my-custom-gpt'],
      supportmode: ['chat'],
      features: {},
    },
  ]
  settingsApiMocks.startProviderModelDiscovery.mockResolvedValueOnce({
    ok: true,
    job: { job_id: 'job-1', kind: 'model_refresh', status: 'finished' },
    result: {
      generated_at: '',
      path: '',
      providers: {
        'official:openai': {
          provider_id: 'official:openai',
          type: 'openai',
          model: 'gpt-6.3-astra',
          available_model_ids: ['gpt-6.3-astra', 'gpt-6.2-sol'],
          model_discovery: { supported: true, source: 'codex', model_count: 2 },
        },
      },
    },
  })
  apiMocks.listProviders.mockResolvedValueOnce(refreshedProviders)

  const onModelsRefreshed = vi.fn()
  const fields = ref<Record<string, unknown>>({
    provider_id: 'official:openai',
    model: 'gpt-5.4',
  })

  app = createApp({
    render: () => h(NodeConfigFields, {
      typeId: 'agent_node',
      schema: {
        provider_id: { type: 'select', label: 'provider_id', options: [{ value: 'official:openai', label: 'OpenAI Codex' }] },
        model: { type: 'combobox', label: 'model', options: [{ value: 'gpt-5.4', label: 'gpt-5.4' }] },
      },
      fields: fields.value,
      providers: [
        {
          id: 'official:openai',
          label: 'OpenAI Codex',
          official: true,
          type: 'openai',
          model: 'gpt-5.4',
          models: ['gpt-5.4'],
          supportmode: ['chat'],
          features: {},
        },
      ],
      availableTools: [],
      onModelsRefreshed,
    }),
  })
  app.mount(root)
  await nextTick()

  const refreshBtn = root.querySelector<HTMLButtonElement>('[data-action="refresh-node-models"]')
  expect(refreshBtn).not.toBeNull()
  refreshBtn!.click()
  await vi.waitFor(() => {
    expect(onModelsRefreshed).toHaveBeenCalledWith('official:openai')
  })

  expect(settingsApiMocks.startProviderModelDiscovery).toHaveBeenCalledWith(30, ['official:openai'])
  expect(apiMocks.listProviders).toHaveBeenCalledTimes(1)

  // Open combobox menu and confirm refreshed options appear immediately
  const toggleBtn = root.querySelector<HTMLButtonElement>('.field-combobox-toggle')!
  toggleBtn.click()
  await nextTick()
  const optionTexts = Array.from(root.querySelectorAll('.field-combobox-option')).map(el => el.textContent?.trim())
  expect(optionTexts).toEqual(['gpt-6.3-astra', 'gpt-6.2-sol', 'my-custom-gpt'])
})

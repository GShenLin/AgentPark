// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createApp, effectScope, h, nextTick, ref, type App } from 'vue'
import { setLocale, useI18n } from '../src/i18n'
import type { ProviderLimitEntry } from '../src/settingsApi'
import ProviderAccountModels from '../src/components/settings/ProviderAccountModels.vue'
import ProviderTestSettingsPanel from '../src/components/settings/ProviderTestSettingsPanel.vue'
import { useAccountModelDiscovery } from '../src/components/settings/useAccountModelDiscovery'

const api = vi.hoisted(() => ({
  getProviderLimits: vi.fn(), getProviderLimitTestJob: vi.fn(),
  startProviderLimitTests: vi.fn(), startProviderModelDiscovery: vi.fn(),
}))
vi.mock('../src/settingsApi', () => api)

const previous = '2026-12-11 11:00:00'
const attempt = '2026-12-14 08:10:00'
const channelTime = '2026-07-14 02:05:00'
const history: ProviderLimitEntry = {
  provider_id: 'official', type: 'openai', model: 'my-model', accessible: true, tested_at: channelTime,
  features: {}, unsupported: {}, available_model_ids: ['my-model', 'available-1'],
  model_discovery: {
    source: 'codex', supported: false, tested_at: attempt, last_success_at: previous,
    reason: 'curl: (28) timeout', client_version_source: 'local_cli', client_version: '0.180.0',
  },
}
const success: ProviderLimitEntry = {
  ...history, available_model_ids: ['refreshed'],
  model_discovery: { source: 'codex', supported: true, tested_at: attempt,
    client_version: '0.180.1', client_version_source: 'npm', model_count: 1 },
}
const limits = (official: ProviderLimitEntry) => ({ generated_at: 'an unrelated snapshot date',
  providers: { other: { ...history, provider_id: 'other', model_discovery: undefined }, official } })
const finished = (official: ProviderLimitEntry) => ({
  job: { kind: 'model_refresh', job_id: 'own', status: 'finished' }, result: limits(official),
})
const occupied = {
  job: { job_id: 'busy', kind: 'limit_test', status: 'running', reused: true }, result: limits(success),
}
const original = useI18n().locale.value
let app: App | undefined
let root: HTMLDivElement
const tick = async (ms = 0) => { await vi.advanceTimersByTimeAsync(ms); await nextTick() }
const button = (selector: string) => root.querySelector<HTMLButtonElement>(selector)!

beforeEach(() => {
  vi.useFakeTimers()
  setLocale('zh-CN')
  root = document.createElement('div')
  api.getProviderLimits.mockResolvedValue(limits(history))
})
afterEach(() => {
  app?.unmount()
  app = undefined
  setLocale(original)
  vi.useRealTimers()
  vi.resetAllMocks()
})

async function openOfficial() {
  app = createApp(ProviderTestSettingsPanel)
  app.mount(root)
  await tick()
  root.querySelectorAll<HTMLButtonElement>('.settings-list-item')[1]!.click()
  await nextTick()
}

test('channel test and model query show distinct timestamps and an explicitly historical directory', async () => {
  const response = { ...history, tested_at: '2026-07-14 02:05:30', accessible: false, access_error: 'HTTP 503' }
  api.getProviderLimits.mockResolvedValue(limits({ ...history, channels: { chat_completions: history, responses: response } }))
  await openOfficial()
  expect(root.querySelector('.provider-health')?.textContent).toContain('通道可用')
  const channels = root.querySelectorAll('.channel-result')
  expect(channels[0]?.textContent).toContain(channelTime)
  expect(channels[1]?.textContent).toContain(response.tested_at)
  expect(root.querySelector('.query-error')?.textContent).toContain('失败')
  expect(root.querySelector('.query-error')?.textContent).toContain(attempt)
  expect(root.textContent).toContain('curl: (28) timeout')
  expect(root.querySelector('.previous-list')?.textContent).toContain(previous)
  expect(root.querySelector('.model-grid')?.textContent).toContain('available-1')
  expect(root.querySelector('.client-version')?.textContent).toContain('本机 CLI')
  expect(root.textContent).not.toContain('an unrelated snapshot date')
  setLocale('en-US')
  await nextTick()
  expect(root.querySelector('.previous-list')?.textContent).toContain('last successful model list')
  expect(button('.detail-head button').textContent).toContain('Refresh models for this provider')
})

test('refreshing a single provider waits for other jobs and never starts inference', async () => {
  api.startProviderModelDiscovery.mockResolvedValueOnce(occupied).mockResolvedValueOnce(finished(success))
  api.getProviderLimitTestJob.mockResolvedValueOnce({ job: { status: 'finished' }, result: limits(success) })
  await openOfficial()
  const refresh = button('.detail-head button')
  refresh.click()
  await tick()
  expect(api.startProviderModelDiscovery).toHaveBeenCalledExactlyOnceWith(30, ['official'])
  expect(refresh.disabled).toBe(true)
  expect(root.querySelector('.job-line')?.textContent).toContain('等待')
  expect(root.querySelector('.model-grid')?.textContent).not.toContain('refreshed')
  await tick(1200)
  expect(api.getProviderLimitTestJob).toHaveBeenCalledWith('busy')
  expect(api.startProviderModelDiscovery).toHaveBeenCalledTimes(2)
  expect(api.startProviderModelDiscovery).toHaveBeenLastCalledWith(30, ['official'])
  expect(api.startProviderLimitTests).not.toHaveBeenCalled()
  expect(refresh.disabled).toBe(false)
  expect(root.querySelector('.previous-list')).toBeNull()
  expect(root.querySelector('.client-version')?.textContent).toContain('npm')
  expect(root.querySelector('.model-grid')?.textContent).toBe('refreshed')
})

test('bulk model refresh still requests all providers and reports job failures', async () => {
  api.startProviderModelDiscovery.mockResolvedValueOnce({
    job: { kind: 'model_refresh', status: 'failed', error: 'read failed' }, result: limits(history),
  })
  await openOfficial()
  button('.test-actions button:nth-child(2)').click()
  await tick()
  expect(api.startProviderModelDiscovery).toHaveBeenCalledExactlyOnceWith(30, undefined)
  expect(api.startProviderLimitTests).not.toHaveBeenCalled()
  expect(root.querySelector('.settings-error')?.textContent).toBe('read failed')
})

test('a channel test request does not claim a running model refresh as its own or queue inference', async () => {
  api.startProviderLimitTests.mockResolvedValueOnce({
    job: { kind: 'model_refresh', status: 'running', job_id: 'another' }, result: limits(success),
  })
  await openOfficial()
  button('.test-actions button:first-child').click()
  await tick(2400)
  expect(api.startProviderLimitTests).toHaveBeenCalledTimes(1)
  expect(api.getProviderLimitTestJob).not.toHaveBeenCalled()
  expect(root.querySelector('.settings-error')?.textContent).toContain('模型列表正在刷新')
  expect(root.querySelector('.model-grid')?.textContent).not.toContain('refreshed')
})

test('an old discovery never supplies candidates without an explicit previous-success timestamp', async () => {
  const limit = ref<ProviderLimitEntry>({ ...history, model_discovery: { supported: false, reason: 'timeout' } })
  const needsSave = ref(false)
  const saving = ref(false)
  const add = vi.fn()
  app = createApp({ render: () => h(ProviderAccountModels, {
    needsSave: needsSave.value, saving: saving.value, busy: false, limit: limit.value,
    allowedModelIds: ['my-model'], onAdd: add,
  }) })
  app.mount(root)
  expect(root.querySelector('select')).toBeNull()
  limit.value = history
  await nextTick()
  expect(root.textContent).toContain('获取模型列表失败')
  expect(root.textContent).toContain(attempt)
  expect(root.textContent).toContain(previous)
  expect(root.textContent).toContain('0.180.0')
  const select = root.querySelector('select')!
  expect(Array.from(select.options, option => option.value)).toEqual(['', 'available-1'])
  select.value = 'available-1'
  select.dispatchEvent(new Event('change'))
  await nextTick()
  button('.account-model-actions:last-child button').click()
  expect(add).toHaveBeenCalledExactlyOnceWith('available-1')
  saving.value = true
  await nextTick()
  expect(select.disabled).toBe(true)
  needsSave.value = true
  await nextTick()
  expect(root.querySelector('select')).toBeNull()
  expect(root.textContent).not.toContain(previous)
})

test('account discovery waits for its own scope and stops polling on disposal', async () => {
  const scope = effectScope()
  const state = scope.run(() => useAccountModelDiscovery())!
  api.startProviderModelDiscovery.mockResolvedValueOnce(occupied).mockResolvedValueOnce(finished(history))
    .mockResolvedValueOnce(occupied)
  api.getProviderLimitTestJob.mockResolvedValueOnce({ job: { status: 'finished' }, result: limits(success) })
  const operation = state.refresh(['official'])
  await tick()
  expect(state.limits.value).toBeNull()
  await tick(500)
  await operation
  expect(state.limits.value?.providers.official?.model_discovery?.last_success_at).toBe(previous)
  expect(state.busyIds.value).toEqual([])
  const pending = state.refresh(['official'])
  await tick()
  scope.stop()
  await tick(500)
  await pending
  expect(api.getProviderLimitTestJob).toHaveBeenCalledTimes(1)
  expect(api.startProviderLimitTests).not.toHaveBeenCalled()
})

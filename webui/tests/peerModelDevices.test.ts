// @vitest-environment happy-dom
import { createApp, h, nextTick, ref } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import ProviderCustomEndpointsSection from '../src/components/settings/ProviderCustomEndpointsSection.vue'
import { peerModelId, usePeerModelDevices } from '../src/components/settings/peerModelDevices'
import type { ProviderCustomEndpoint } from '../src/settingsApi'

const api = vi.hoisted(() => ({
  requestApiJson: vi.fn(),
  addProviderCustomEndpoint: vi.fn(),
  updateProviderCustomEndpoint: vi.fn(),
}))
vi.mock('../src/api', () => ({ ...api, getActiveApiBase: () => 'http://localhost:5173' }))
vi.mock('../src/settingsApi', () => api)

const id = 'a'.repeat(64)
const baseUrl = 'http://127.0.0.1:9777/api/peer-model/' + id + '/v1'
const device = { id, baseUrl, name: '工作站', connected: true }
const root = document.createElement('div')
const cleanup: Array<() => void> = []
beforeEach(() => {
  vi.clearAllMocks()
  api.requestApiJson.mockResolvedValue({ pending: false, devices: [device] })
})
afterEach(() => { cleanup.splice(0).forEach(fn => fn()) })

async function mount(endpoints: ProviderCustomEndpoint[] = [], provider = 'openai') {
  const records = ref(endpoints)
  const directory = usePeerModelDevices()
  const app = createApp({
    render: () => h(ProviderCustomEndpointsSection, {
      providerAuthId: provider, endpoints: records.value, accounts: [], activeAccountId: '', disabled: false,
      directory: provider === 'openai' ? directory : undefined,
      onStatus: status => { records.value = status.customEndpoints ?? [] },
    }),
  })
  app.mount(root)
  cleanup.push(() => app.unmount())
  await click(endpoints.length ? 'edit-endpoint' : 'add-custom-endpoint')
}
async function click(action: string) {
  root.querySelector<HTMLButtonElement>('[data-action="' + action + '"]')!.click()
  await nextTick()
  await Promise.resolve()
  await nextTick()
}
async function choose(value: string) {
  const select = root.querySelector('select')!
  select.value = value
  select.dispatchEvent(new Event('change'))
  await nextTick()
}
async function save() {
  root.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }))
  await Promise.resolve()
  await nextTick()
}

it('keeps the typed URL, saves the selected device, and reopens it by name', async () => {
  const record = { id: 'ep1', label: '', baseUrl }
  api.addProviderCustomEndpoint.mockResolvedValue({ customEndpoints: [record] })
  await mount()
  expect(api.requestApiJson).toHaveBeenCalledWith('http://localhost:5173', '/api/peer-model/devices')
  const input = root.querySelector<HTMLInputElement>('.endpoint-address input')!
  input.value = 'https://example.org/v1'
  input.dispatchEvent(new Event('input'))
  await nextTick()
  await choose(id)
  expect(root.querySelector('.endpoint-address input')).toBeNull()
  await choose('manual')
  expect(root.querySelector<HTMLInputElement>('.endpoint-address input')!.value).toBe(input.value)
  await choose(id)
  await save()
  expect(api.addProviderCustomEndpoint).toHaveBeenCalledWith('openai', { baseUrl, label: '' })
  expect(root.querySelector('.custom-endpoint-card__url')!.textContent).toContain('工作站')
  expect(root.textContent).not.toContain(id)
  await click('edit-endpoint')
  expect(root.querySelector('select')!.value).toBe(id)
  await save()
  expect(api.updateProviderCustomEndpoint).toHaveBeenCalledWith('openai', 'ep1', { baseUrl, label: '' })
})

it('retains a missing device and permits refresh after a directory error', async () => {
  api.requestApiJson.mockRejectedValueOnce(new Error('directory unavailable'))
  await mount([{ id: 'ep1', label: '', baseUrl }])
  expect(root.querySelector('[role=alert]')?.textContent).toContain('directory unavailable')
  expect(root.querySelector('select')!.value).toBe(id)
  await choose('refresh')
  await nextTick()
  expect(root.querySelector('select')!.textContent).toContain('工作站')
  expect(root.querySelector('select')!.value).toBe(id)
})

it('leaves other providers manual and never treats external URLs as device URLs', async () => {
  await mount([], 'anthropic')
  expect(root.querySelector('.endpoint-address input')).not.toBeNull()
  expect(root.querySelector('select')).toBeNull()
  expect(api.requestApiJson).not.toHaveBeenCalled()
  expect(peerModelId(baseUrl.replace('127.0.0.1', 'example.com'))).toBe('')
  expect(peerModelId(baseUrl + '/other')).toBe('')
})

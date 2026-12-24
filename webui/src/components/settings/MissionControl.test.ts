// @vitest-environment happy-dom
import { createApp, h, nextTick } from 'vue'
import { afterEach, expect, test, vi } from 'vitest'
import { setLocale } from '../../i18n'
import { requestApiJson } from '../../api'
import MissionControl from './MissionControl.vue'
import { satellites } from './missionActivity'

vi.mock('../../api', () => ({ getActiveApiBase: () => '', requestApiJson: vi.fn() }))
const api = vi.mocked(requestApiJson)
afterEach(() => {
  vi.useRealTimers()
  vi.resetAllMocks()
})
function mount() {
  vi.useFakeTimers()
  setLocale('zh-CN')
  const host = document.createElement('div')
  const app = createApp({ render: () => h(MissionControl, {
    settings: { director: {source: 'auto'}, ov25_observer: false },
    expert: { id: 'expert', name: 'expert', model: 'lead', provider_id: 'provider' },
  }) })
  app.mount(host)
  return { host, app }
}

test('displays last known assignments, stops live animation on disconnect and cleans up polling', async () => {
  const nodes = Object.fromEntries(['director', ...satellites].map(role => [role, {
    model: 'runtime', action: 'thinking', state: 'working', since: 1000, frame: 32, latency: 82,
    detail: 'last observation', assignment: role + ' task',
  }]))
  const s = {id:'one', nodes, phase:'running', started:1000, updated:4000, ended:false,
    events: [{role:'actor', at:3900, action:'decision', detail:'move'}]}
  api.mockResolvedValueOnce({now:5000,sessions:[s]})
    .mockResolvedValueOnce({now:20000,sessions:[{...s,phase:'disconnected'}]})
  const {host,app} = mount()
  try {
    await vi.advanceTimersByTimeAsync(1)
    expect(host.querySelectorAll('.flow')).toHaveLength(6)
    host.querySelector<HTMLButtonElement>('[data-node=actor]')!.click()
    await nextTick()
    const detail = host.querySelector('.mc-inspect')!
    expect(detail.textContent).toContain('actor task')
    expect(detail.textContent).toContain('82 ms')
    host.querySelector<HTMLButtonElement>('.mc-tabs button:last-of-type')!.click()
    await nextTick()
    expect(detail.textContent).toContain('move')
    await vi.advanceTimersByTimeAsync(1200)
    expect(host.querySelector('.flow')).toBeNull()
    expect(host.textContent).toContain('当前活动未知')
    expect(host.textContent).not.toContain('推理中')
  } finally { app.unmount() }
  await vi.advanceTimersByTimeAsync(5000)
  expect(api).toHaveBeenCalledTimes(2)
})

test('recovers from a failed request without inventing a running mission', async () => {
  api.mockRejectedValueOnce(new Error('unavailable')).mockResolvedValueOnce({now:5000,sessions:[]})
  const {host,app} = mount()
  try {
    await vi.advanceTimersByTimeAsync(1)
    expect(host.querySelector('[role=alert]')?.textContent).toContain('unavailable')
    await vi.advanceTimersByTimeAsync(3500)
    expect(host.querySelector('.mission-panel')?.getAttribute('data-phase')).toBe('standby')
    expect(host.querySelector('[data-node=director]')?.textContent).toContain('lead')
    expect(host.querySelector('[data-node=observer]')?.textContent).toContain('未启用')
    expect(host.querySelector('.flow')).toBeNull()
  } finally { app.unmount() }
})

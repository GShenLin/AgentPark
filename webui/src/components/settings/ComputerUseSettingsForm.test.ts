// @vitest-environment happy-dom
import { createApp, h, nextTick, reactive } from 'vue'
import { expect, test, vi } from 'vitest'
import type { ProviderInfo } from '../../api'
import { setLocale } from '../../i18n'
import ComputerUseSettingsForm from './ComputerUseSettingsForm.vue'

vi.mock('../../api', async original => ({
  ...await original<typeof import('../../api')>(),
  requestApiJson: vi.fn(async () => ({ now: Date.now(), sessions: [], records: [] })),
}))

function makeSettings(actorOverride: Record<string, string> = {}) {
  return {
    memory_space: 'default',
    review_grace_sec: 120,
    actor: { source: 'custom', provider_id: 'GPT_GSL', model: 'gpt-6.2-sol', reasoning_effort: '', ...actorOverride },
    verifier: { source: 'actor', provider_id: '', model: '', reasoning_effort: '' },
    planner: { source: 'actor', provider_id: '', model: '', reasoning_effort: '' },
    review: { source: 'actor', provider_id: '', model: '', reasoning_effort: '' },
    research: { source: 'agent', provider_id: '', model: '', reasoning_effort: '' },
    assistance: 'auto',
    desktop_steps: 12,
    game_steps: null,
    progress_timeout_sec: null,
    enable_hud: true,
    use_websocket: true,
    stream_steps: true,
    tracker_backend: 'auto',
    coast_ms: 400,
    pitch_enabled: true,
    auto_calibrate: true,
    stuck_detection: true,
    threat_detection: false,
    auto_learn: false,
    rounds: 1,
    round_sec: null,
  }
}

const providers: ProviderInfo[] = [
  {
    id: 'GPT_GSL',
    type: 'openai',
    supportmode: ['chat'],
    model: 'gpt-6.2-sol',
    models: ['gpt-6.2-sol', 'gpt-6.1-sol', 'gpt-6.2-astra', 'gpt-6.3-astra'],
  },
  {
    id: 'Ark',
    type: 'doubao',
    supportmode: ['chat'],
    model: '',
  },
]

test('complex mode leads with the expert binding and fast mode only displays the actor', async () => {
  setLocale('zh-CN')
  const host = document.createElement('div')
  const state = reactive({ data: {
    ...makeSettings(), complex_mission: true, director_profile: 'ComputerUseDirector',
    director: { source: 'auto', provider_id: '', model: '', reasoning_effort: '' },
  } as Record<string, unknown> })
  const app = createApp({
    render: () => h(ComputerUseSettingsForm, {
      data: state.data, providers,
      directors: [{ id: 'ComputerUseDirector', name: 'Director', provider_id: 'GPT_Official', model: 'gpt-6.3-astra', web_search: 'enabled', tools: ['system_tools'] }],
      'onUpdate:data': (next: Record<string, unknown>) => { state.data = next },
    }),
  })
  try {
    app.mount(host)
    expect(host.querySelectorAll('[data-node]').length).toBe(7)
    const lead = host.querySelector('article[data-role]')!
    expect(lead.getAttribute('data-role')).toBe('director')
    expect(lead.textContent).toContain('GPT_Official / gpt-6.3-astra')
    expect(host.textContent).toContain('专家原生联网搜索已开启 · system_tools')
    const source = lead.querySelector('select')!
    source.value = 'custom'
    source.dispatchEvent(new Event('change'))
    await nextTick()
    expect(lead.querySelectorAll('select').length).toBeGreaterThan(2)
    state.data.complex_mission = false
    await nextTick()
    expect(Array.from(host.querySelectorAll('article[data-role]'), el => el.getAttribute('data-role'))).toEqual(['actor'])
    expect(host.querySelector('[name="ov25_observer"]')).toBeNull()
    expect(host.querySelector('.mission-panel')).toBeNull()
  } finally {
    app.unmount()
  }
})

test('renders all configured provider models in a select dropdown and supports changing models', async () => {
  setLocale('zh-CN')
  const host = document.createElement('div')
  const state = reactive<{ data: Record<string, unknown> }>({ data: makeSettings() })
  const app = createApp({
    render: () => h(ComputerUseSettingsForm, {
      data: state.data,
      providers,
      'onUpdate:data': (next: Record<string, unknown>) => { state.data = next },
    }),
  })
  try {
    app.mount(host)
    const actor = host.querySelector('article[data-role="actor"]')!
    const selects = actor.querySelectorAll('select')
    expect(selects).toHaveLength(4)
    const modelSelect = selects[3] as HTMLSelectElement
    const optionValues = Array.from(modelSelect.options).map(option => option.value)
    expect(optionValues).toEqual(['gpt-6.2-sol', 'gpt-6.1-sol', 'gpt-6.2-astra', 'gpt-6.3-astra'])
    expect(modelSelect.value).toBe('gpt-6.2-sol')

    modelSelect.value = 'gpt-6.3-astra'
    modelSelect.dispatchEvent(new Event('change'))
    await nextTick()
    expect((state.data.actor as { model: string }).model).toBe('gpt-6.3-astra')
  } finally {
    app.unmount()
  }
})

test('preserves unlisted saved model and falls back to text input when provider has no configured models', async () => {
  setLocale('zh-CN')
  const host = document.createElement('div')
  const state = reactive<{ data: Record<string, unknown> }>({
    data: makeSettings({ model: 'legacy-model' }),
  })
  const app = createApp({
    render: () => h(ComputerUseSettingsForm, {
      data: state.data,
      providers,
      'onUpdate:data': (next: Record<string, unknown>) => { state.data = next },
    }),
  })
  try {
    app.mount(host)
    const actor = host.querySelector('article[data-role="actor"]')!
    const providerSelect = actor.querySelectorAll('select')[2] as HTMLSelectElement
    const modelSelect = actor.querySelectorAll('select')[3] as HTMLSelectElement
    expect(Array.from(modelSelect.options).map(option => option.value)).toEqual([
      'legacy-model', 'gpt-6.2-sol', 'gpt-6.1-sol', 'gpt-6.2-astra', 'gpt-6.3-astra',
    ])
    expect(modelSelect.options[0]?.disabled).toBe(true)

    providerSelect.value = 'Ark'
    providerSelect.dispatchEvent(new Event('change'))
    await nextTick()
    expect((state.data.actor as { provider_id: string; model: string })).toMatchObject({
      provider_id: 'Ark',
      model: '',
    })
    expect(actor.querySelectorAll('select')).toHaveLength(3)
    const input = actor.querySelector('input') as HTMLInputElement
    expect(input).not.toBeNull()
    input.value = 'custom-ark-model'
    input.dispatchEvent(new Event('input'))
    await nextTick()
    expect((state.data.actor as { model: string }).model).toBe('custom-ark-model')
  } finally {
    app.unmount()
  }
})

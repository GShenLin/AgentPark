// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import ComputerUseSettingsForm from './ComputerUseSettingsForm.vue'

function makeSettings(overrides: Record<string, unknown> = {}) {
  return {
    provider_id: '',
    model: '',
    reasoning_effort: 'low',
    desktop_steps: 12,
    game_steps: null,
    enable_hud: true,
    use_websocket: true,
    stream_steps: true,
    live_review_interval_ms: 250,
    ...overrides,
  }
}

describe('ComputerUseSettingsForm', () => {
  it('renders streamlined actor and execution controls and updates provider/model', async () => {
    const updates: Record<string, unknown>[] = []
    const root = document.createElement('div')
    document.body.appendChild(root)
    const app = createApp({
      render: () => h(ComputerUseSettingsForm, {
        data: makeSettings(),
        providers: [{ id: 'krill', models: ['gpt-6-astra', 'gpt-6-sol'] } as any],
        automatic: { provider_id: 'deepseek', model: 'deepseek-flash' },
        'onUpdate:data': (next: Record<string, unknown>) => updates.push(next),
      }),
    })
    app.mount(root)
    await nextTick()

    expect(root.textContent).toContain('deepseek / deepseek-flash')
    const selects = root.querySelectorAll('select')
    selects[0].value = 'krill'
    selects[0].dispatchEvent(new Event('change'))
    await nextTick()

    expect(updates[0]).toMatchObject({ provider_id: 'krill', model: 'gpt-6-astra' })
    app.unmount()
    root.remove()
  })
})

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
    mcp: {
      server_name: 'agentpark-computer-use',
      default_image_profile: 'fast',
      max_image_width: 960,
      jpeg_quality: 74,
      return_screenshot_on_act: true,
      idle_session_timeout_sec: 300,
      default_record_fps: 30,
      default_record_width: 1280,
      allowed_controls: 'all',
    },
    complex: {
      server_name: 'agentpark-computer-use-complex',
      coach_provider_id: '',
      coach_model: '',
      coach_reasoning_effort: 'medium',
      max_rounds: 12,
      round_review_sec: 18,
      flight_recorder_sec: 15,
      max_keyframes_per_review: 4,
      auto_record_video: false,
      verify_completion: true,
    },
    ...overrides,
  }
}

describe('ComputerUseSettingsForm', () => {
  it('renders streamlined actor, execution, MCP, and Complex Mode controls and updates settings', async () => {
    const updates: Record<string, unknown>[] = []
    const root = document.createElement('div')
    document.body.appendChild(root)
    const app = createApp({
      render: () => h(ComputerUseSettingsForm, {
        data: makeSettings(),
        providers: [{ id: 'krill', models: ['gpt-6-astra', 'gpt-6-sol'] } as any],
        automatic: { provider_id: 'deepseek', model: 'deepseek-flash' },
        mcpEndpoint: {
          server_name: 'agentpark-computer-use',
          command: 'python',
          args: ['-m', 'src.computer_use.mcp'],
          cwd: 'C:/Project/AgentPark',
        },
        complexMcpEndpoint: {
          server_name: 'agentpark-computer-use-complex',
          command: 'python',
          args: ['-m', 'src.computer_use.complex_mcp'],
          cwd: 'C:/Project/AgentPark',
        },
        'onUpdate:data': (next: Record<string, unknown>) => updates.push(next),
      }),
    })
    app.mount(root)
    await nextTick()

    expect(root.textContent).toContain('deepseek / deepseek-flash')
    expect(root.textContent).toContain('python -m src.computer_use.mcp')
    expect(root.textContent).toContain('python -m src.computer_use.complex_mcp')
    const providerSelect = root.querySelector('select')
    expect(providerSelect).not.toBeNull()
    if (!providerSelect) throw new Error('Expected provider select to render')
    providerSelect.value = 'krill'
    providerSelect.dispatchEvent(new Event('change'))
    await nextTick()

    expect(updates[0]).toMatchObject({ provider_id: 'krill', model: 'gpt-6-astra' })

    expect(root.querySelector('input[name="mcp_enabled"]')).toBeNull()
    const shotToggle = root.querySelector('input[name="mcp_return_screenshot_on_act"]') as HTMLInputElement
    expect(shotToggle).not.toBeNull()
    shotToggle.click()
    await nextTick()
    expect(updates[updates.length - 1]).toMatchObject({ mcp: expect.objectContaining({ return_screenshot_on_act: false }) })

    const verifyToggle = root.querySelector('input[name="complex_verify_completion"]') as HTMLInputElement
    expect(verifyToggle).not.toBeNull()
    verifyToggle.click()
    await nextTick()
    expect(updates[updates.length - 1]).toMatchObject({ complex: expect.objectContaining({ verify_completion: false }) })

    app.unmount()
    root.remove()
  })
})

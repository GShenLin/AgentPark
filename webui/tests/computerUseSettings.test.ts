// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import ComputerUseSettingsForm from '../src/components/settings/ComputerUseSettingsForm.vue'

describe('computerUseSettings', () => {
  it('toggles enable_hud cleanly', async () => {
    const updates: Record<string, unknown>[] = []
    const root = document.createElement('div')
    document.body.appendChild(root)
    const app = createApp({
      render: () => h(ComputerUseSettingsForm, {
        data: {
          provider_id: 'krill',
          model: 'gpt-6-astra',
          reasoning_effort: 'low',
          desktop_steps: 12,
          game_steps: null,
          enable_hud: true,
          use_websocket: true,
          stream_steps: true,
          live_review_interval_ms: 250,
        },
        providers: [{ id: 'krill', models: ['gpt-6-astra'] } as any],
        'onUpdate:data': (next: Record<string, unknown>) => updates.push(next),
      }),
    })
    app.mount(root)
    await nextTick()

    const hudBox = root.querySelector('input[name="enable_hud"]') as HTMLInputElement
    expect(hudBox).not.toBeNull()
    hudBox.click()
    await nextTick()
    expect(updates[updates.length - 1]).toMatchObject({ enable_hud: false })

    const shotBox = root.querySelector('input[name="mcp_return_screenshot_on_act"]') as HTMLInputElement
    expect(shotBox).not.toBeNull()
    shotBox.click()
    await nextTick()
    expect(updates[updates.length - 1]).toMatchObject({ mcp: expect.objectContaining({ return_screenshot_on_act: false }) })

    const recBox = root.querySelector('input[name="complex_auto_record_video"]') as HTMLInputElement
    expect(recBox).not.toBeNull()
    recBox.click()
    await nextTick()
    expect(updates[updates.length - 1]).toMatchObject({ complex: expect.objectContaining({ auto_record_video: true }) })

    app.unmount()
    root.remove()
  })
})

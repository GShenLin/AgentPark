// @vitest-environment happy-dom
import { createApp, h, nextTick, ref } from 'vue'
import { describe, expect, it } from 'vitest'
import { DEFAULT_SETTINGS_SECTIONS, groupSettingsSections, virtualSettingsSections } from '../src/components/settings/settingsSections'
import ComputerUseSettingsForm from '../src/components/settings/ComputerUseSettingsForm.vue'
import type { ProviderInfo } from '../src/api'

describe('Computer Use in project settings', () => {
  it('uses the normal saved section on desktop and mobile', () => {
    const group = groupSettingsSections(DEFAULT_SETTINGS_SECTIONS).find(g => g.key === 'capabilities')
    expect(group?.sections.find(s => s.id === 'computer-use')?.filename).toBe('computer-use.local.json')
    expect(virtualSettingsSections.has('computer-use')).toBe(false)
  })

  it('edits roles without copying secrets and supports no inactivity cutoff', async () => {
    const base = { source: 'actor', model: '', provider_id: '', reasoning_effort: '' }
    const data = ref<Record<string, any>>({
      actor: { ...base, source: 'auto' }, verifier: base, planner: base, review: base,
      research: { ...base, source: 'agent' }, assistance: 'auto',
      desktop_steps: 12, game_steps: null, progress_timeout_sec: 30, rounds: 2, round_sec: null,
    })
    const providers = [{ id: 'p', model: 'vision', models: ['vision', 'fast'], apiKey: 'private' }] as unknown as ProviderInfo[]
    const el = document.createElement('div')
    const app = createApp(() => h(ComputerUseSettingsForm, { data: data.value, providers,
      'onUpdate:data': (v: Record<string, unknown>) => { data.value = v } }))
    document.body.appendChild(el)
    app.mount(el)
    async function choose(role: string, i: number, value: string) {
      const field = el.querySelectorAll<HTMLSelectElement>(`[data-role="${role}"] select`)[i]!
      field.value = value
      field.dispatchEvent(new Event('change'))
      await nextTick()
    }
    try {
      await choose('actor', 0, 'custom')
      await choose('actor', 2, 'p')
      await choose('actor', 1, 'low')
      expect(data.value.actor).toEqual({ source: 'custom', model: 'vision', provider_id: 'p', reasoning_effort: 'low' })
      expect(el.querySelector('option[value="fast"]')).toBeTruthy()
      await choose('planner', 0, 'custom')
      await choose('planner', 2, 'p')
      el.querySelector('button')!.click()
      await nextTick()
      expect(data.value.planner).toEqual(base)
      expect(data.value.research.source).toBe('agent')
      expect(el.querySelector('input[name="timeout_sec"]')).toBeNull()
      expect(el.querySelector('input[name="round_sec"]')).toBeTruthy()
      const cutoff = el.querySelector<HTMLInputElement>('input[name="progress_timeout_sec"]')!
      cutoff.value = ''
      cutoff.dispatchEvent(new Event('input'))
      await nextTick()
      expect(data.value.progress_timeout_sec).toBeNull()
      expect(el.querySelector('input[name="cooperative"]')).toBeNull()
      expect(JSON.stringify(data.value)).not.toContain('private')
      expect(data.value).not.toHaveProperty('enabled')
    } finally {
      app.unmount()
      el.remove()
    }
  })
})

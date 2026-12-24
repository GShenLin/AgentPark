// @vitest-environment happy-dom
import { createApp, h, nextTick, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { DEFAULT_SETTINGS_SECTIONS, groupSettingsSections, virtualSettingsSections } from '../src/components/settings/settingsSections'
import ComputerUseSettingsForm from '../src/components/settings/ComputerUseSettingsForm.vue'
import type { ProviderInfo } from '../src/api'

vi.mock('../src/api', async original => ({
  ...await original<typeof import('../src/api')>(),
  requestApiJson: vi.fn(async () => ({ now: Date.now(), sessions: [], records: [] })),
}))

describe('Computer Use in project settings', () => {
  it('uses the normal saved section on desktop and mobile', () => {
    const group = groupSettingsSections(DEFAULT_SETTINGS_SECTIONS).find(g => g.key === 'capabilities')
    expect(group?.sections.find(s => s.id === 'computer-use')?.filename).toBe('computer-use.local.json')
    expect(virtualSettingsSections.has('computer-use')).toBe(false)
  })

  it('edits roles without copying secrets and supports no inactivity cutoff', async () => {
    const base = { source: 'actor', model: '', provider_id: '', reasoning_effort: '' }
    const data = ref<Record<string, any>>({
      complex_mission: false, director: { ...base, source: 'auto' }, director_profile: 'ComputerUseDirector',
      director_interval_sec: 30, replay_frames: 8, memory_depth: 5,
      actor: { ...base, source: 'auto' }, verifier: base, planner: base, review: base,
      research: { ...base, source: 'agent' }, assistance: 'auto',
      desktop_steps: 12, game_steps: null, progress_timeout_sec: 30, rounds: 2, round_sec: null,
    })
    const providers = [{ id: 'p', model: 'vision', models: ['vision', 'fast'], apiKey: 'private' }] as unknown as ProviderInfo[]
    const el = document.createElement('div')
    const directors = [{ id: 'ComputerUseDirector', name: 'Director', provider_id: 'local', model: 'director-vision' }]
    const app = createApp(() => h(ComputerUseSettingsForm, { data: data.value, providers, directors,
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
      expect(el.querySelectorAll('[data-role]')).toHaveLength(1)
      const toggle = el.querySelector<HTMLInputElement>('input[name="complex_mission"]')!
      toggle.click()
      await nextTick()
      expect(data.value.complex_mission).toBe(true)
      expect(el.querySelectorAll('[data-role]')).toHaveLength(6)
      expect(el.querySelector('[data-role="director"]')?.textContent).toContain('local / director-vision')
      await choose('director', 0, 'custom')
      await choose('director', 2, 'p')
      expect(data.value.director.model).toBe('vision')
      await choose('planner', 0, 'custom')
      await choose('planner', 2, 'p')
      el.querySelector<HTMLButtonElement>('.settings-group > header button')!.click()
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
      toggle.click()
      await nextTick()
      expect(el.querySelector('input[name="replay_frames"]')).toBeNull()
      expect(data.value.director.model).toBe('vision')
    } finally {
      app.unmount()
      el.remove()
    }
  })
})

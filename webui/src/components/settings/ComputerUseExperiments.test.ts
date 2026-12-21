// @vitest-environment happy-dom
import { createApp, nextTick } from 'vue'
import { expect, test } from 'vitest'
import { setLocale } from '../../i18n'
import ComputerUseExperiments from './ComputerUseExperiments.vue'

test('all move identities and provisional contacts remain distinct in both locales', async () => {
  setLocale('zh-CN')
  const host = document.createElement('div')
  const moves = Array.from({ length: 63 }, (_, i) => ({
    id: i + 1, name: 'phase-' + (i + 1), validated: false, tracked_views: 1, observed_leads_ms: [180],
    verified_matches: 0, rejected: 0, timing_experiments: 1, recent_trials: [],
  }))
  const app = createApp(ComputerUseExperiments, { moves, query: '', impacts: [
    { frame: 22, at_ms: 870, linked_move: 63, refuted: false, replaced: false,
      evidence: { response: { control: 'x', companion: 'v' }, press_lead_ms: -21, overlap: false },
      finding: 'late', next_test: 'advance', target_lead_ms: 122, observed_horizon_ms: 180 },
    { frame: 39, at_ms: 1700, linked_move: null, refuted: true, replaced: false,
      evidence: { overlap: false }, finding: 'no_press', next_test: 'first_trial', target_lead_ms: 999 },
  ] })
  try {
    app.mount(host)
    expect(host.querySelectorAll('article')).toHaveLength(65)
    expect(host.textContent).toContain('phase-63')
    expect(host.textContent).toContain('下降后 21 ms')
    expect(host.textContent).toContain('拟提前 122 ms')
    expect(host.textContent).not.toContain('999 ms')
    expect(host.textContent).not.toContain('computerUse.')
    setLocale('en-US')
    await nextTick()
    expect(host.textContent).toContain('After drop 21 ms')
    expect(host.textContent).toContain('Proposed lead 122 ms')
    expect(host.textContent).not.toContain('computerUse.')
  } finally {
    app.unmount()
  }
})

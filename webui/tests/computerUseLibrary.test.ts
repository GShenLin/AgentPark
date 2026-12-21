// @vitest-environment happy-dom
import { createApp, h, nextTick } from 'vue'
import { expect, it, vi } from 'vitest'
import { requestApiJson } from '../src/api'
import ComputerUseLibrary from '../src/components/settings/ComputerUseLibrary.vue'

vi.mock('../src/api', () => ({ getActiveApiBase: () => '', requestApiJson: vi.fn() }))

it('loads saved controls and map names on demand, filters and submits a revisioned correction', async () => {
  const record = { application: 'test', key: 'key', revision: 'rev', updated: 1, kind: 'bindings',
    bindings: [{control: 'a', meaning: 'Left step', context: 'play', gesture: 'press', evidence: 'moved'}] }
  const learning = { application: 'test', key: 'test', revision: 'rev2', updated: 3, kind: 'learning',
    latest: 5, places: ['courtyard'], meter: 'HP', prerequisites: [], incidents: [], reviews: [],
    journeys: [], rules: [], mechanics: [], cue_examples: [], entry_examples: [], references: [] }
  const response = { space: 'test', path: 'test', records: [record, learning,
    {application:'test', kind:'maps', key:'map', updated:2, surfaces: {town:['gate']}}] }
  const api = vi.mocked(requestApiJson).mockResolvedValue(response)
  const el = document.createElement('div')
  document.body.appendChild(el)
  const app = createApp(() => h(ComputerUseLibrary, {space:'test'}))
  app.mount(el)
  try {
    expect(api).not.toHaveBeenCalled()
    el.querySelector('button')!.click()
    await vi.waitFor(() => expect(el.textContent).toContain('Left step'))
    expect(el.textContent).toContain('town')
    const search = el.querySelector('input')!
    search.value = 'left'
    search.dispatchEvent(new Event('input'))
    await nextTick()
    expect(el.textContent).not.toContain('town')
    vi.stubGlobal('prompt', () => 'Move left')
    el.querySelector<HTMLButtonElement>('.item button')!.click()
    await nextTick()
    expect(JSON.parse(String(api.mock.calls.at(-1)![2]?.body))).toEqual({
      kind:'bindings', key:'key', revision:'rev', action:'correct', meaning:'Move left', index:0, space:'test',
    })
  } finally {
    app.unmount()
    el.remove()
    vi.unstubAllGlobals()
  }
})

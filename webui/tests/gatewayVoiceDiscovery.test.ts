// @vitest-environment happy-dom
import { createApp, h, nextTick, ref } from 'vue'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import NodeConfigFields from '../src/components/agent-board/NodeConfigFields.vue'
import { parseGatewayVoiceResponse } from '../src/voice/useGatewayVoiceDiscovery'
import { setLocale } from '../src/i18n'

const request = vi.hoisted(() => vi.fn())
vi.mock('../src/api', async (original) => ({
  ...await original<typeof import('../src/api')>(),
  getActiveApiBase: () => 'https://client.test',
  requestApiJson: request,
}))

const model = { id: 'voice-model', label: 'Voice model', voices: [{ id: 'marin', label: 'Marin' }] }
const catalog = {
  id: 'agentpark-realtime', label: 'Gateway', delegation: true, node_owned_dialogue: false,
  models: [model, { id: 'other', label: 'Other', voices: [{ id: 'cedar', label: 'Cedar' }] }],
}
const direct = { ...catalog, id: 'openai-realtime' }
const unmounts: (() => void)[] = []
beforeEach(() => { request.mockReset(); setLocale('en-US') })
afterEach(() => { unmounts.splice(0).forEach(close => close()); setLocale('en-US') })

function mount(candidates: string[], saved = {}, options: { direct?: boolean; typeId?: string; forPreset?: boolean } = {}) {
  const fields = ref({ voice_provider_id: '', voice_model: '', voice: '', ...saved })
  const ids = ref(candidates)
  const node = ref('node1')
  const onUpdate = vi.fn((key: string, value: string) => { fields.value = { ...fields.value, [key]: value } })
  const root = document.createElement('div')
  const app = createApp({
    render: () => h(NodeConfigFields, {
      typeId: options.typeId ?? 'agent_node', resetKey: node.value, forPreset: options.forPreset,
      providers: [], availableTools: [], fields: fields.value,
      schema: {
        voice_provider_id: {
          type: 'select', label: '语音 Provider', gateway_candidates: [...ids.value],
          catalogs: options.direct ? { direct } : {},
          options: [
            { value: '', label: '请选择语音 Provider' },
            ...(options.direct ? [{ value: 'direct', label: 'Direct' }] : []),
          ],
        },
        voice_model: { type: 'select', label: '语音模型', options: [] },
        voice: { type: 'select', label: '音色', options: [] },
      },
      onUpdateField: onUpdate,
    }),
  })
  app.mount(root)
  unmounts.push(() => app.unmount())
  async function toggle(open: boolean) {
    const details = root.querySelector('details')!
    details.open = open
    details.dispatchEvent(new Event('toggle'))
    await nextTick()
  }
  const selects = () => [...root.querySelectorAll('select')]
  const providers = () => [...selects()[0]!.options].map(item => item.value)
  async function choose(index: number, value: string) {
    const select = selects()[index]!
    select.value = value
    select.dispatchEvent(new Event('change'))
    await nextTick()
  }
  return { root, toggle, fields, node, ids, onUpdate, selects, providers, choose }
}

it('only discovers on expansion, merges results, and saves only explicit selections with their model and tone', async () => {
  request.mockResolvedValue({ catalog })
  const ui = mount(['AgentPark', 'AgentPark', 'direct'], {}, { direct: true })
  await nextTick()
  expect(request).not.toHaveBeenCalled()
  expect(ui.providers()).toEqual(['', 'direct'])
  await ui.toggle(true)
  await vi.waitFor(() => expect(ui.providers()).toEqual(['', 'direct', 'AgentPark']))
  expect(request).toHaveBeenCalledWith('https://client.test', '/api/settings/providers/realtime-discovery',
    expect.objectContaining({ method: 'POST', body: JSON.stringify({ provider_id: 'AgentPark' }), signal: expect.anything() }))
  expect(ui.onUpdate).not.toHaveBeenCalled()
  await ui.choose(0, 'AgentPark')
  expect(ui.fields.value).toEqual({ voice_provider_id: 'AgentPark', voice_model: model.id, voice: 'marin' })
  expect(ui.root.textContent).toContain('WebRTC')
  await ui.choose(1, 'other')
  expect(ui.fields.value.voice).toBe('cedar')
  await ui.choose(0, 'direct')
  expect(ui.root.textContent).not.toContain('WebRTC')
  expect(ui.fields.value).toEqual({ voice_provider_id: 'direct', voice_model: model.id, voice: 'marin' })
  expect(request).toHaveBeenCalledTimes(1)
})

it('bounds parallel requests and keeps the configured order even when responses arrive out of order', async () => {
  const finish = new Map<string, (result: unknown) => void>()
  request.mockImplementation((_base, _path, init) => new Promise(resolve => {
    finish.set(JSON.parse(init.body).provider_id, resolve)
  }))
  const ui = mount(['first', 'second', 'third', 'fourth'])
  await ui.toggle(true)
  expect(request).toHaveBeenCalledTimes(3)
  expect(ui.root.textContent).toContain('0/4')
  finish.get('second')!({ catalog })
  await vi.waitFor(() => expect(ui.providers()).toContain('second'))
  expect(request).toHaveBeenCalledTimes(4)
  expect(ui.root.textContent).toContain('1/4')
  finish.get('fourth')!({ catalog })
  finish.get('third')!({ catalog: null })
  finish.get('first')!({ catalog })
  await vi.waitFor(() => expect(ui.providers()).toEqual(['', 'first', 'second', 'fourth']))
  expect(ui.root.querySelector('[role=status]')).toBeNull()
  expect(ui.onUpdate).not.toHaveBeenCalled()
})

it('aborts when closing or switching nodes, ignores stale responses, and retries on reopening', async () => {
  const replies: ((value: unknown) => void)[] = []
  request.mockImplementation(() => new Promise(resolve => { replies.push(resolve) }))
  const ui = mount(['AgentPark'])
  await ui.toggle(true)
  await ui.toggle(false)
  expect(request.mock.calls[0]![2].signal.aborted).toBe(true)
  await ui.toggle(true)
  ui.node.value = 'node2'
  await nextTick()
  expect(request.mock.calls[1]![2].signal.aborted).toBe(true)
  expect(ui.root.querySelector('details')!.open).toBe(false)
  expect(request).toHaveBeenCalledTimes(2)
  await ui.toggle(true)
  replies[2]!({ catalog: null })
  replies[0]!({ catalog })
  replies[1]!({ unexpected: true })
  await vi.waitFor(() => expect(ui.root.textContent).toContain('No voice providers available'))
  expect(ui.root.querySelector('[role=alert]')).toBeNull()
  expect(ui.providers()).toEqual([''])
  expect(ui.onUpdate).not.toHaveBeenCalled()
})

it('preserves an unverified saved provider, model and voice, including after a request failure', async () => {
  const saved = { voice_provider_id: 'AgentPark', voice_model: model.id, voice: 'marin' }
  let reject!: (e: Error) => void
  request.mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail })).mockResolvedValue({ catalog })
  const ui = mount(['AgentPark'], saved)
  await ui.toggle(true)
  expect(ui.selects().map(item => item.value)).toEqual(Object.values(saved))
  expect(ui.root.textContent).not.toContain('unavailable')
  reject(new Error('HTTP 401'))
  await vi.waitFor(() => expect(ui.root.querySelector('[role=alert]')?.textContent).toContain('HTTP 401'))
  expect(ui.root.textContent).toContain('AgentPark')
  expect(ui.selects().map(item => item.value)).toEqual(Object.values(saved))
  await ui.toggle(false)
  await ui.toggle(true)
  await vi.waitFor(() => expect(ui.root.textContent).toContain('WebRTC'))
  expect(ui.providers()).toEqual(['', 'AgentPark'])
  expect(ui.selects().map(item => item.value)).toEqual(Object.values(saved))
  expect(ui.onUpdate).not.toHaveBeenCalled()
})

it('cancels obsolete candidates without losing the selected direct provider', async () => {
  const saved = { voice_provider_id: 'direct', voice_model: model.id, voice: 'marin' }
  let finish!: (result: unknown) => void
  request.mockImplementationOnce(() => new Promise(resolve => { finish = resolve })).mockResolvedValue({ catalog })
  const ui = mount(['first'], saved, { direct: true })
  await ui.toggle(true)
  ui.ids.value = ['second']
  await nextTick()
  expect(request.mock.calls[0]![2].signal.aborted).toBe(true)
  finish({ catalog })
  await vi.waitFor(() => expect(ui.providers()).toEqual(['', 'direct', 'second']))
  expect(ui.selects().map(item => item.value)).toEqual(Object.values(saved))
  expect(ui.onUpdate).not.toHaveBeenCalled()
})

it('rejects malformed candidates without contacting a provider', async () => {
  const ui = mount(['', 'valid'])
  await ui.toggle(true)
  expect(ui.root.querySelector('[role=alert]')!.textContent).toContain('saved provider list is invalid')
  expect(request).not.toHaveBeenCalled()
})

it('keeps direct options available on invalid gateway data and translates discovery errors', async () => {
  request.mockResolvedValue({ catalog: { ...catalog, models: [{ ...model, voices: [] }] } })
  const ui = mount(['bad'], {}, { direct: true })
  await ui.toggle(true)
  await vi.waitFor(() => expect(ui.root.textContent).toContain('invalid voice catalog'))
  setLocale('zh-CN')
  await nextTick()
  expect(ui.root.textContent).toContain('无法获取「bad」的语音模型')
  expect(ui.providers()).toEqual(['', 'direct'])
  await ui.choose(0, 'direct')
  expect(ui.fields.value.voice).toBe('marin')
})

it('does not discover gateway models for a preset, a non-agent or an empty candidate list', async () => {
  const preset = mount(['AgentPark'], {}, { forPreset: true })
  await preset.toggle(true)
  const other = mount(['AgentPark'], {}, { typeId: 'codex_node' })
  expect(other.root.querySelector('details')).toBeNull()
  const empty = mount([])
  await empty.toggle(true)
  expect(empty.root.textContent).toContain('No voice providers available')
  expect(request).not.toHaveBeenCalled()
})

it('requires a complete, unambiguous gateway voice response', () => {
  expect(parseGatewayVoiceResponse({ catalog: null })).toBeNull()
  for (const bad of [null, undefined, {}, { model: 'plain' }, { catalog: direct }, { catalog: { ...catalog, delegation: false } },
    { catalog: { ...catalog, node_owned_dialogue: true } }, { catalog: { ...catalog, models: [model, model] } },
    { catalog: { ...catalog, models: [{ ...model, voices: [{ id: 'v' }] }] } }]) {
    expect(() => parseGatewayVoiceResponse(bad)).toThrow('invalid voice catalog')
  }
})

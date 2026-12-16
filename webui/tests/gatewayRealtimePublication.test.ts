// @vitest-environment happy-dom
import { createApp, nextTick } from 'vue'
import { it, expect, vi } from 'vitest'
import type { GatewayProvider, GatewaySettings } from '../src/gatewayApi'
import { getGatewaySettings, updateGatewaySettings, testGateway } from '../src/gatewayApi'
import GatewaySettingsPanel from '../src/components/settings/GatewaySettingsPanel.vue'
import { useGatewayModelEditor } from '../src/components/settings/gatewayModelEditor'

vi.mock('../src/gatewayApi', () => ({
  getGatewaySettings: vi.fn(), updateGatewaySettings: vi.fn(), testGateway: vi.fn(),
}))
vi.mock('../src/components/settings/GatewayEgressPanel.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/settings/GatewayAccessPanel.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/i18n', () => ({ t: (key: string) => key }))

const official: GatewayProvider = {
  id: 'official', model: 'chat-1', protocol: 'responses', protocols: ['responses'], authProvider: 'openai',
  kind: 'provider', realtimeModel: 'gpt-realtime-2.1',
}
const voice = { id: official.realtimeModel!, providerId: official.id, enabled: true, protocols: ['realtime_calls'] }

it('keeps voice opt-in separate from all default protocols and handles a removed credential', () => {
  const source = { ...official }
  const editor = useGatewayModelEditor([], () => [source])
  editor.addGroup()
  editor.groups.value[0]!.modelIds[0]!.value = official.model
  expect(editor.prepareModels()[0]!.protocols).toEqual(['responses'])
  editor.addRealtimeGroup()
  expect(editor.prepareModels()[1]).toEqual(voice)
  expect(editor.realtimeChoices()).toHaveLength(0)
  editor.groups.value[1]!.settings.protocols.push('responses')
  expect(() => editor.prepareModels()).toThrow()
  editor.groups.value[1]!.settings.protocols.pop()
  delete source.realtimeModel
  expect(() => editor.prepareModels()).toThrow()
})

it('publishes voice from the selected official account only, and never tests voice as text', async () => {
  const settings: GatewaySettings = {
    enabled: true, requireApiKey: false, keys: [], models: [], sourceErrors: [],
    providers: [{ ...official, id: 'chat-only', realtimeModel: undefined }, official, { ...official, id: 'second' }],
  }
  vi.mocked(getGatewaySettings).mockResolvedValue(settings)
  vi.mocked(updateGatewaySettings).mockImplementation(async payload => ({ ...settings, ...payload }))
  const root = document.createElement('div')
  const app = createApp(GatewaySettingsPanel)
  const settle = async () => { await Promise.resolve(); await Promise.resolve(); await nextTick() }
  const click = async (key: string) => {
    const button = Array.from(root.querySelectorAll('button')).find(item => item.textContent?.trim() === key)
    expect(button?.disabled).toBe(false)
    button!.click()
    await settle()
  }
  try {
    app.mount(root)
    await settle()
    await click('gateway.addRealtime')
    const source = root.querySelector<HTMLSelectElement>('.model-form select')!
    expect(Array.from(source.options, option => option.value)).toEqual(['', 'official', 'second'])
    expect(source.value).toBe('')
    expect(root.querySelector('.model-form .protocol-field')).toBeNull()
    expect(root.querySelector('.model-form')?.textContent).toContain('gateway.realtimeHelp')
    source.value = 'official'
    source.dispatchEvent(new Event('change'))
    await settle()
    expect(root.querySelector('.model-form')?.textContent).toContain(official.realtimeModel)
    await click('gateway.saveOptions')
    expect(updateGatewaySettings).toHaveBeenCalledExactlyOnceWith({
      enabled: true, requireApiKey: false, models: [voice],
    })
    expect(root.querySelector('.test-form')).toBeNull()
    expect(testGateway).not.toHaveBeenCalled()
  } finally {
    app.unmount()
  }
})

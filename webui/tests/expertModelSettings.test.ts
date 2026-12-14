// @vitest-environment happy-dom
import { createApp, nextTick } from 'vue'
import { afterEach, expect, it, vi } from 'vitest'
import SettingsPage from '../src/components/SettingsPage.vue'
import { setLocale } from '../src/i18n'

afterEach(() => vi.unstubAllGlobals())

it('saves the selected expert from either button and refreshes warnings without losing other edits', async () => {
  setLocale('en-US')
  const id = 'NodeMemoryExtraction'
  let binding: Record<string, string> = { provider_id: 'missing' }
  let rejectWrite = false
  const writes: Record<string, string>[] = []
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    if (url === '/api/settings/defaults') {
      expect(init.method).not.toBe('PUT')
      return Response.json({ section: 'defaults', data: {}, profile_warnings: binding.provider_id === 'missing'
        ? [{ field: 'longTermMemory.extract_profile_id', en: 'Missing provider', zh: '提供商不存在' }] : [] })
    }
    if (url === '/api/profiles/local-models') return Response.json({ default: {}, experts: { [id]: binding }, fields: [] })
    if (url === '/api/profiles/local-models/' + id && init.method === 'PUT') {
      if (rejectWrite) return Response.json({ detail: 'write failed' }, { status: 400 })
      binding = JSON.parse(String(init.body))
      writes.push(binding)
      return Response.json(binding)
    }
    if (url === '/api/profiles/agents') return Response.json({
      profiles: [id, 'OtherExpert'].map(key => ({ id: key, name: key, node_type_id: 'agent_node' })),
    })
    if (url === '/api/providers') return Response.json({ providers: [{ id: 'available', model: 'test-model' }] })
    if (url === '/api/tools') return Response.json({ tools: [] })
    if (url === '/api/paste-agent/config') return Response.json({ profile_id: id })
    if (url.startsWith('/api/nodes/templates/')) return Response.json({ schema: {}, fields: {} })
    throw new Error('Unexpected request ' + url)
  })

  const root = document.createElement('div')
  const app = createApp(SettingsPage, { focusedSection: 'defaults' })
  app.mount(root)
  try {
    const expert = () => [...root.querySelectorAll('section')].find(el => el.querySelector(':scope > h2')?.textContent === 'Expert models on this device')!
    const toolbarSave = () => root.querySelector<HTMLButtonElement>('.editor-toolbar button.primary')!
    const expertSave = () => expert().querySelector<HTMLButtonElement>('button.primary')!
    await vi.waitFor(() => expect(expert()?.querySelector('fieldset')).toBeTruthy(), { timeout: 5000 })
    expect(root.querySelector('.settings-warning')?.textContent).toContain('Missing provider')
    expert().querySelector<HTMLButtonElement>('fieldset button')!.click()
    await nextTick()
    expect(expert().textContent).toContain('Unsaved model settings for ' + id)
    expect(toolbarSave().disabled).toBe(false)
    const selected = expert().querySelector('select')!
    vi.stubGlobal('confirm', () => false)
    selected.value = 'OtherExpert'
    selected.dispatchEvent(new Event('change'))
    await nextTick()
    expect(selected.value).toBe(id)
    rejectWrite = true
    toolbarSave().click()
    await vi.waitFor(() => expect(expert().querySelector('[role=alert]')?.textContent).toContain('write failed'))
    expect(root.querySelector('.settings-warning')).toBeTruthy()
    expect(expertSave().disabled).toBe(false)
    rejectWrite = false
    toolbarSave().click()
    await vi.waitFor(() => expect(root.querySelector('.settings-warning')).toBeNull())
    expect(writes).toEqual([{}])
    expect(expert().textContent).toContain('Model settings for ' + id + ' saved')
    expect(toolbarSave().disabled).toBe(true)

    const width = root.querySelector<HTMLInputElement>('input[min="360"]')!
    width.value = '760'
    width.dispatchEvent(new Event('input'))
    const provider = expert().querySelectorAll('select')[1]!
    provider.value = 'available'
    provider.dispatchEvent(new Event('change'))
    await nextTick()
    expertSave().click()
    await vi.waitFor(() => expect(expertSave().disabled).toBe(true))
    expect(writes).toEqual([{}, { provider_id: 'available' }])
    expect(width.value).toBe('760')
    expect(toolbarSave().disabled).toBe(false)
  } finally {
    app.unmount()
  }
})

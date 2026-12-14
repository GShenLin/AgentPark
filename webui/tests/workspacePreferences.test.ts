import { expect, it, vi } from 'vitest'
import { initializeWorkspacePreferences, workspacePreferences, updateWorkspacePreferences } from '../src/workspacePreferences'

it('restores valid device preferences and saves changes before applying them', () => {
  const dataset: Record<string, string> = {}
  const localStorage = {
    getItem: vi.fn(() => JSON.stringify({ fontSize: 'large', queueSend: 'wait', progress: 'invalid', startVoiceMuted: true })),
    setItem: vi.fn<(key: string, value: string) => void>(),
  }
  vi.stubGlobal('document', { documentElement: { dataset } })
  vi.stubGlobal('window', { localStorage, addEventListener: vi.fn() })
  try {
    initializeWorkspacePreferences()
    expect(workspacePreferences).toMatchObject({ fontSize: 'large', queueSend: 'wait', progress: 'collapsed', startVoiceMuted: true })
    expect(dataset.chatFontSize).toBe('large')
    updateWorkspacePreferences({ fontSize: 'small', progress: 'answers' })
    expect(dataset.chatFontSize).toBe('small')
    expect(JSON.parse(localStorage.setItem.mock.calls[0]![1])).toMatchObject({ queueSend: 'wait', progress: 'answers' })
    localStorage.setItem.mockImplementationOnce(() => { throw new Error('Storage denied') })
    expect(() => updateWorkspacePreferences({ fontSize: 'standard' })).toThrow('Storage denied')
    expect(workspacePreferences.fontSize).toBe('small')
  } finally {
    vi.unstubAllGlobals()
  }
})

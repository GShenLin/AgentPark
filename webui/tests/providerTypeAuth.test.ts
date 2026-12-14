import { expect, it, vi } from 'vitest'
import { getProviderAuthStatus, type CodexAuthStatus } from '../src/settingsApi'
import { createProviderTypeDrafts } from '../src/components/settings/providerConfigDefaults'
import { useCodexOfficialAuth } from '../src/components/settings/useCodexOfficialAuth'

vi.mock('../src/settingsApi', () => ({ getProviderAuthStatus: vi.fn() }))
vi.mock('vue', async (original) => ({ ...await original<typeof import('vue')>(), onBeforeUnmount: vi.fn() }))

it('keeps account and endpoint selections local to one type and one editor', () => {
  const drafts = createProviderTypeDrafts()
  const original = { type: 'openai', authMode: 'codex', authProvider: 'openai', authAccountId: 'first', baseUrl: 'codex-url', models: ['chat'] }
  const gemini = drafts.change(original, 'gemini')
  expect(gemini).toEqual({ type: 'gemini', models: ['chat'] })
  const configured = { ...gemini, authAccountId: 'second', apiKey: 'test-key' }
  expect(drafts.change(configured, 'openai')).toEqual(original)
  expect(drafts.change(original, 'gemini')).toEqual(configured)
  drafts.clear()
  expect(drafts.change(original, 'gemini')).toEqual(gemini)
})

it('ignores late status even after switching back to the same type', async () => {
  const auth = useCodexOfficialAuth()
  const current: CodexAuthStatus = { authorized: true, email: 'new@example.test', planType: '', accountIdSuffix: '', expiresAt: '', needsRefresh: false, authPath: '', error: '' }
  let finish!: (value: CodexAuthStatus) => void
  vi.mocked(getProviderAuthStatus).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    .mockResolvedValueOnce({ ...current, provider: 'gemini' }).mockResolvedValueOnce(current)
  const late = auth.loadStatus('openai')
  await auth.loadStatus('gemini')
  const latest = auth.loadStatus('openai')
  expect(auth.status.value).toBeNull()
  await latest
  finish({ ...current, email: 'old@example.test' })
  await late
  expect(auth.status.value).toEqual(current)
})

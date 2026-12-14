import { expect, it } from 'vitest'
import { reactive } from 'vue'
import type { CompactionCatalog } from '../src/conversationContextSettings'
import { conflictingModels, defaultPolicy, materializeCatalog } from '../src/components/settings/compactionForm'

const defaults: CompactionCatalog = {
  input_tokens: 24000, retain_tokens: 6000, summary_tokens: 2000, profile_id: '', overrides: [],
  runtime: {
    toolContextCompactionEnabled: false, toolContextCompactionEveryToolCalls: 30,
    toolContextCompactionInputTokens: 0, toolContextCompactionCurrentInputTokens: 0,
    toolContextCompactionOutputTokens: 0, toolContextCompactionContextPercent: 0,
    toolContextCompactionMaxPromptChars: 200000, toolContextCompactionMaxCandidateChars: 50000,
    toolContextCompactionReplacementMaxChars: 50000, toolResultSubmissionMaxChars: 50000,
    modelContextWindowTokens: 0, sessionContextCompactionEnabled: false,
    sessionContextCompactionThresholdPercent: 80, sessionContextCompactionRetainPercent: 16,
    sessionContextCompactionMaxAttempts: 3,
  },
}

it('copies a reactive default into an independent model policy including runtime settings', () => {
  const catalog = reactive(materializeCatalog({ summary_tokens: 4000, runtime: { toolContextCompactionInputTokens: 200000 } }, defaults))
  const policy = defaultPolicy(catalog)
  policy.runtime.toolContextCompactionInputTokens = 120000
  expect(catalog.runtime.toolContextCompactionInputTokens).toBe(200000)
  expect(policy.summary_tokens).toBe(4000)
  expect(policy).not.toHaveProperty('overrides')
})

it('identifies duplicate IDs across assignments while treating model IDs as exact names', () => {
  const catalog = materializeCatalog({}, defaults)
  catalog.overrides = [
    { id: 'one', name: 'One', model_ids: ['model-a', 'model-b'], policy: defaultPolicy(catalog) },
    { id: 'two', name: 'Two', model_ids: ['model-b', 'MODEL-A'], policy: defaultPolicy(catalog) },
  ]
  expect(conflictingModels(catalog)).toEqual(['model-b'])
})

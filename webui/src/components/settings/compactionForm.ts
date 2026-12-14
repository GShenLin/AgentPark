import type { CompactionCatalog, CompactionPolicy, RuntimeCompactionSettings } from '../../conversationContextSettings'

export type RuntimeNumberKey = { [K in keyof RuntimeCompactionSettings]: RuntimeCompactionSettings[K] extends number ? K : never }[keyof RuntimeCompactionSettings]
export type RuntimeField = { key: RuntimeNumberKey; min: number; max?: number }

export const toolFields: RuntimeField[] = [
  { key: 'toolContextCompactionEveryToolCalls', min: 0 },
  { key: 'toolContextCompactionInputTokens', min: 0 },
  { key: 'toolContextCompactionOutputTokens', min: 0 },
  { key: 'toolContextCompactionCurrentInputTokens', min: 0 },
  { key: 'toolContextCompactionContextPercent', min: 0, max: 100 },
]
export const sessionFields: RuntimeField[] = [
  { key: 'sessionContextCompactionThresholdPercent', min: 1, max: 100 },
  { key: 'sessionContextCompactionRetainPercent', min: 1, max: 100 },
  { key: 'sessionContextCompactionMaxAttempts', min: 1, max: 5 },
]
export const advancedFields: RuntimeField[] = [
  { key: 'toolContextCompactionMaxPromptChars', min: 1000 },
  { key: 'toolContextCompactionMaxCandidateChars', min: 1000 },
  { key: 'toolContextCompactionReplacementMaxChars', min: 4000 },
]

export function materializeCatalog(data: Record<string, unknown>, defaults: CompactionCatalog): CompactionCatalog {
  return { ...defaults, ...data, runtime: { ...defaults.runtime, ...data.runtime as Partial<RuntimeCompactionSettings> } }
}

export function defaultPolicy(catalog: CompactionCatalog): CompactionPolicy {
  const { overrides: _overrides, ...policy } = catalog
  return JSON.parse(JSON.stringify(policy)) as CompactionPolicy
}

export function conflictingModels(catalog: CompactionCatalog): string[] {
  const seen = new Set<string>()
  const conflicts = new Set<string>()
  for (const entry of catalog.overrides) {
    for (const id of entry.model_ids) {
      if (seen.has(id)) conflicts.add(id)
      seen.add(id)
    }
  }
  return [...conflicts]
}

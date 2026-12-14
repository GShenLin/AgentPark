export interface ConversationContextSettings {
  input_tokens: number
  retain_tokens: number
  summary_tokens: number
  profile_id: string
}

export interface RuntimeCompactionSettings {
  toolContextCompactionEnabled: boolean
  toolContextCompactionEveryToolCalls: number
  toolContextCompactionInputTokens: number
  toolContextCompactionCurrentInputTokens: number
  toolContextCompactionOutputTokens: number
  toolContextCompactionContextPercent: number
  toolContextCompactionMaxPromptChars: number
  toolContextCompactionMaxCandidateChars: number
  toolContextCompactionReplacementMaxChars: number
  toolResultSubmissionMaxChars: number
  modelContextWindowTokens: number
  sessionContextCompactionEnabled: boolean
  sessionContextCompactionThresholdPercent: number
  sessionContextCompactionRetainPercent: number
  sessionContextCompactionMaxAttempts: number
}

export interface CompactionPolicy extends ConversationContextSettings {
  runtime: RuntimeCompactionSettings
}

export interface ModelCompactionPolicy {
  id: string
  name: string
  model_ids: string[]
  policy: CompactionPolicy
}

export interface CompactionCatalog extends CompactionPolicy {
  overrides: ModelCompactionPolicy[]
}

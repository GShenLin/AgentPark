export type ProviderCredentialActivation =
  | { kind: 'oauth'; accountId: string; authProvider: string }
  | { kind: 'api_key'; accountId: string; authProvider: string; baseUrl: string }

const OAUTH_PROVIDER_MAP: Record<string, string> = {
  openai: 'openai',
  claude: 'anthropic',
  kimi: 'kimi',
  grok: 'xai',
  deepseek: 'deepseek',
  doubao: 'doubao',
}

const OFFICIAL_OAUTH_BASE_URLS: Record<string, string> = {
  openai: 'https://chatgpt.com/backend-api/codex',
  claude: 'https://api.anthropic.com/v1',
  anthropic: 'https://api.anthropic.com/v1',
  kimi: 'https://api.kimi.com/coding/v1',
  grok: 'https://api.x.ai/v1',
  xai: 'https://api.x.ai/v1',
  deepseek: 'https://api.deepseek.com',
  doubao: 'https://ark.cn-beijing.volces.com/api/v3',
}

const OFFICIAL_API_BASE_URLS: Record<string, string> = {
  antigravity: 'https://generativelanguage.googleapis.com/v1beta',
  openai: 'https://api.openai.com/v1',
  claude: 'https://api.anthropic.com/v1',
  anthropic: 'https://api.anthropic.com/v1',
  gemini: 'https://generativelanguage.googleapis.com/v1beta',
  'gemini-cli': 'https://generativelanguage.googleapis.com/v1beta',
  'qwen-code': 'https://dashscope.aliyuncs.com/compatible-mode/v1',
  deepseek: 'https://api.deepseek.com',
  kimi: 'https://api.moonshot.cn/v1',
  grok: 'https://api.x.ai/v1',
  xai: 'https://api.x.ai/v1',
  doubao: 'https://ark.cn-beijing.volces.com/api/v3',
  'doubao-cli': 'https://ark.cn-beijing.volces.com/api/v3',
  zhipu: 'https://open.bigmodel.cn/api/paas/v4',
  hyper3d: 'https://api.hyper3d.com/api/v2',
}

export function oauthProviderForType(providerType: string): string {
  const normalized = String(providerType || '').trim().toLowerCase()
  return OAUTH_PROVIDER_MAP[normalized] || ''
}

export function normalizeProviderAuthId(providerType: string, explicitAuthProvider = ''): string {
  const explicit = String(explicitAuthProvider || '').trim().toLowerCase()
  if (explicit) return explicit
  const normalized = String(providerType || '').trim().toLowerCase()
  if (!normalized) return ''
  return OAUTH_PROVIDER_MAP[normalized] || normalized
}

export function officialOAuthBaseUrl(providerType: string): string {
  const normalized = String(providerType || '').trim().toLowerCase()
  return OFFICIAL_OAUTH_BASE_URLS[normalized] || ''
}

export function officialApiBaseUrl(providerType: string): string {
  const normalized = String(providerType || '').trim().toLowerCase()
  return OFFICIAL_API_BASE_URLS[normalized] || ''
}

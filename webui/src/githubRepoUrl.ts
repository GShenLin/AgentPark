export type ParsedGithubRepo = {
  owner: string
  repo: string
  cloneUrl: string
}

const GITHUB_HOSTS = new Set(['github.com', 'www.github.com'])
const GITHUB_OWNER_RE = /^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$/
const GITHUB_REPO_RE = /^[A-Za-z0-9._-]{1,100}$/
const SCP_GITHUB_RE = /^git@github\.com:([^/\s]+)\/([^/\s]+)$/i
const WINDOWS_RESERVED_NAMES = new Set([
  'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$',
  ...Array.from('123456789¹²³', i => `COM${i}`),
  ...Array.from('123456789¹²³', i => `LPT${i}`),
])

function validateOwnerRepo(owner: string, rawRepo: string): { owner: string; repo: string } | null {
  const repo = rawRepo.toLowerCase().endsWith('.git') ? rawRepo.slice(0, -4) : rawRepo
  if (!owner || owner === '.' || owner === '..' || !GITHUB_OWNER_RE.test(owner)) return null
  if (!repo || repo === '.' || repo === '..' || !GITHUB_REPO_RE.test(repo)) return null
  return { owner, repo }
}

export function parseGithubRepoUrl(raw: string): ParsedGithubRepo | null {
  const candidate = String(raw || '').trim()
  if (!candidate || candidate.startsWith('-') || /[\s\x00-\x1f]/.test(candidate)) return null

  const scpMatch = SCP_GITHUB_RE.exec(candidate)
  if (scpMatch) {
    const valid = validateOwnerRepo(scpMatch[1]!, scpMatch[2]!)
    if (!valid) return null
    return {
      ...valid,
      cloneUrl: `git@github.com:${valid.owner}/${valid.repo}.git`,
    }
  }

  const lower = candidate.toLowerCase()
  const normalizedInput = lower.startsWith('github.com/') || lower.startsWith('www.github.com/')
    ? `https://${candidate}`
    : candidate

  let parsed: URL
  try {
    parsed = new URL(normalizedInput)
  } catch {
    return null
  }

  const scheme = parsed.protocol.toLowerCase()
  const host = parsed.hostname.toLowerCase()
  if (!GITHUB_HOSTS.has(host) || parsed.search || parsed.hash || parsed.port) return null

  if (scheme === 'http:' || scheme === 'https:') {
    if (parsed.username || parsed.password) return null
  } else if (scheme === 'ssh:') {
    if (parsed.username !== 'git' || parsed.password) return null
  } else {
    return null
  }

  const rawPath = parsed.pathname.endsWith('/') ? parsed.pathname.slice(0, -1) : parsed.pathname
  if (!rawPath.startsWith('/')) return null
  const segments = rawPath.slice(1).split('/')
  if (segments.length !== 2 || segments.some(part => !part)) return null
  const valid = validateOwnerRepo(segments[0]!, segments[1]!)
  if (!valid) return null

  return {
    ...valid,
    cloneUrl: scheme === 'ssh:'
      ? `ssh://git@github.com/${valid.owner}/${valid.repo}.git`
      : `https://github.com/${valid.owner}/${valid.repo}.git`,
  }
}

export function isValidProjectFolderName(raw: string): boolean {
  const value = String(raw || '')
  if (!value.trim() || value === '.' || value === '..') return false
  if (/[\/\\<>:"|?*\x00-\x1f]/.test(value)) return false
  if (value.endsWith('.') || value.endsWith(' ')) return false
  const stem = value.split('.')[0]!.toUpperCase()
  return !WINDOWS_RESERVED_NAMES.has(stem)
}

export function joinTargetPath(parentPath: string, folderName: string): string {
  const parent = String(parentPath || '').trim()
  const child = String(folderName || '').trim()
  if (!parent || !child) return ''
  const separator = parent.includes('\\') && !parent.includes('/') ? '\\' : '/'
  const trimmedParent = parent.endsWith('/') || parent.endsWith('\\') ? parent : `${parent}${separator}`
  return `${trimmedParent}${child}`
}

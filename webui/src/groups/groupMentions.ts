import type { GroupMember } from './groupApi'

export type GroupNodeConfig = { state?: string; DisplayName?: string; name?: string }

export type GroupMentionOption = {
  id: string
  kind: 'member' | 'all'
  token: string
  label: string
  nodeId?: string
  isLeader?: boolean
  role?: string
  searchTerms: string[]
}

export type GroupMentionMatch = {
  query: string
  start: number
  end: number
}

export type GroupMentionResolution =
  | { kind: 'none' }
  | { kind: 'all' }
  | { kind: 'members'; nodeIds: string[] }

const BROADCAST_TOKENS = ['everyone', '所有人', '全员'] as const
const LEADING_BLOCKED = new Set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_./%+@＠\\-')
const TRAILING_WORD_RE = /[\p{L}\p{N}_-]/u

export function memberDisplayName(nodeId: string, nodeConfigs?: Record<string, GroupNodeConfig>): string {
  const cfg = nodeConfigs?.[nodeId]
  const raw = String(cfg?.DisplayName || cfg?.name || '').trim()
  return raw || nodeId
}

function uniqueDisplayNames(
  members: readonly GroupMember[],
  nodeConfigs?: Record<string, GroupNodeConfig>,
): Map<string, string> {
  const nodeIdsLower = new Set(members.map(member => member.node_id.toLowerCase()))
  const owners = new Map<string, Set<string>>()
  const register = (label: string, nodeId: string) => {
    const key = label.toLowerCase()
    let set = owners.get(key)
    if (!set) {
      set = new Set()
      owners.set(key, set)
    }
    set.add(nodeId)
  }
  for (const member of members) {
    register(member.node_id, member.node_id)
    const display = memberDisplayName(member.node_id, nodeConfigs)
    if (display !== member.node_id) register(display, member.node_id)
  }
  const unique = new Map<string, string>()
  for (const member of members) {
    const display = memberDisplayName(member.node_id, nodeConfigs)
    if (display === member.node_id) continue
    const key = display.toLowerCase()
    if (!nodeIdsLower.has(key) && owners.get(key)?.size === 1) {
      unique.set(member.node_id, display)
    }
  }
  return unique
}

export function buildGroupMentionOptions(
  members: readonly GroupMember[],
  leaderId: string | null,
  nodeConfigs?: Record<string, GroupNodeConfig>,
): GroupMentionOption[] {
  if (!members.length) return []
  const uniqueDisplays = uniqueDisplayNames(members, nodeConfigs)
  const memberOptions: GroupMentionOption[] = members.map(member => {
    const display = memberDisplayName(member.node_id, nodeConfigs)
    const token = uniqueDisplays.get(member.node_id) ?? member.node_id
    return {
      id: `member:${member.node_id}`,
      kind: 'member',
      token,
      label: display,
      nodeId: member.node_id,
      isLeader: member.node_id === leaderId,
      role: member.role.trim(),
      searchTerms: [display, member.node_id, member.role].filter(Boolean),
    }
  })
  const allOption: GroupMentionOption = {
    id: 'all:everyone',
    kind: 'all',
    token: 'everyone',
    label: 'everyone',
    role: '全组成员（唤醒组内全部成员）',
    searchTerms: ['everyone', 'all', '所有人', '全员', '全组成员'],
  }
  return [...memberOptions, allOption]
}

export function groupMentionAt(text: string, start: number, end = start): GroupMentionMatch | null {
  if (start !== end) return null
  const match = /(?:^|[^A-Za-z0-9_./%+@＠\\-])[@＠]([\p{L}\p{N}_./\\-]*)$/u.exec(text.slice(0, start))
  if (!match) return null
  const suffix = /^[\p{L}\p{N}_./\\-]*/u.exec(text.slice(start))?.[0] ?? ''
  return { query: match[1]!, start: start - match[1]!.length - 1, end: start + suffix.length }
}

export function filterGroupMentionOptions(
  options: readonly GroupMentionOption[],
  query: string,
): GroupMentionOption[] {
  const needle = query.trim().toLowerCase()
  if (!needle) return [...options]
  return options.filter(option =>
    option.searchTerms.some(term => term.toLowerCase().includes(needle)),
  )
}

type MentionCandidate = { token: string; nodeId: string | null; caseInsensitive: boolean }

function buildCandidates(
  members: readonly GroupMember[],
  nodeConfigs?: Record<string, GroupNodeConfig>,
): MentionCandidate[] {
  const uniqueDisplays = uniqueDisplayNames(members, nodeConfigs)
  const entries: Array<{ token: string; nodeId: string }> = []
  for (const member of members) {
    entries.push({ token: member.node_id, nodeId: member.node_id })
    const display = uniqueDisplays.get(member.node_id)
    if (display) entries.push({ token: display, nodeId: member.node_id })
  }

  const exactMap = new Map<string, string>()
  const ciOwners = new Map<string, Set<string>>()
  for (const entry of entries) {
    if (!exactMap.has(entry.token)) exactMap.set(entry.token, entry.nodeId)
    const lower = entry.token.toLowerCase()
    let set = ciOwners.get(lower)
    if (!set) {
      set = new Set()
      ciOwners.set(lower, set)
    }
    set.add(entry.nodeId)
  }

  const candidates: MentionCandidate[] = []
  for (const [token, nodeId] of exactMap) {
    candidates.push({ token, nodeId, caseInsensitive: false })
  }
  for (const [lower, owners] of ciOwners) {
    if (owners.size === 1) {
      candidates.push({ token: lower, nodeId: [...owners][0]!, caseInsensitive: true })
    }
  }
  for (const token of BROADCAST_TOKENS) {
    const lower = token.toLowerCase()
    if (!ciOwners.has(lower)) {
      candidates.push({ token: lower, nodeId: null, caseInsensitive: true })
    }
  }

  candidates.sort((a, b) =>
    (b.token.length - a.token.length)
    || ((a.caseInsensitive ? 1 : 0) - (b.caseInsensitive ? 1 : 0))
    || ((a.nodeId === null ? 1 : 0) - (b.nodeId === null ? 1 : 0)),
  )
  return candidates
}

function isLeadingBoundary(text: string, index: number): boolean {
  return index === 0 || !LEADING_BLOCKED.has(text[index - 1]!)
}

function isTrailingBoundary(text: string, end: number): boolean {
  return end >= text.length || !TRAILING_WORD_RE.test(text[end]!)
}

export function resolveGroupMentions(
  text: string,
  members: readonly GroupMember[],
  nodeConfigs?: Record<string, GroupNodeConfig>,
): GroupMentionResolution {
  if (!text || (!text.includes('@') && !text.includes('＠')) || !members.length) {
    return { kind: 'none' }
  }
  const candidates = buildCandidates(members, nodeConfigs)
  let broadcast = false
  const nodeIds: string[] = []
  const seen = new Set<string>()

  let index = 0
  while (index < text.length) {
    const ch = text[index]
    if ((ch === '@' || ch === '＠') && isLeadingBoundary(text, index)) {
      const start = index + 1
      let matchedEnd: number | null = null
      for (const candidate of candidates) {
        const end = start + candidate.token.length
        if (end > text.length || !isTrailingBoundary(text, end)) continue
        const segment = text.slice(start, end)
        const matched = candidate.caseInsensitive
          ? segment.toLowerCase() === candidate.token
          : segment === candidate.token
        if (!matched) continue
        if (candidate.nodeId === null) {
          broadcast = true
        } else if (!seen.has(candidate.nodeId)) {
          seen.add(candidate.nodeId)
          nodeIds.push(candidate.nodeId)
        }
        matchedEnd = end
        break
      }
      if (matchedEnd !== null) {
        index = matchedEnd
        continue
      }
    }
    index += 1
  }

  if (broadcast) return { kind: 'all' }
  if (nodeIds.length) return { kind: 'members', nodeIds }
  return { kind: 'none' }
}

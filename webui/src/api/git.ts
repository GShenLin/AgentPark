import { readActiveApiBase, requestApiJson } from './http'

export type VcsProvider = 'auto' | 'git' | 'svn' | 'perforce'
export type ResolvedVcsProvider = 'git' | 'svn' | 'perforce'
export type GitDiffScope = 'unstaged' | 'staged' | 'untracked' | 'commit'
export type GitIgnoreTarget = 'file' | 'folder' | 'extension'

export type PerforceConnectionConfig = {
  p4port: string
  p4user: string
  p4client: string
}

export type GitStatusEntry = {
  path: string
  original_path?: string | null
  index_status: string
  worktree_status: string
  staged: boolean
  unstaged: boolean
  untracked: boolean
  conflicted: boolean
}

export type GitRemoteInfo = {
  name: string
  url: string
}

export type GitStatusResponse = {
  vcs?: ResolvedVcsProvider
  available_vcs?: ResolvedVcsProvider[]
  is_repo: boolean
  workspace_path: string
  repo_root: string
  branch: string
  upstream: string
  ahead: number
  behind: number
  detached: boolean
  has_commits: boolean
  merging: boolean
  rebasing: boolean
  remote_name?: string
  remote_url?: string
  remotes?: GitRemoteInfo[]
  entries: GitStatusEntry[]
  p4_config?: PerforceConnectionConfig | null
  cli_available?: boolean
  unavailable_reason?: string
  remote_enabled?: boolean
  remote_worker_id?: string
  node_working?: boolean
}

export type GitDiffResponse = {
  path: string
  scope: GitDiffScope
  patch: string
  is_binary: boolean
  truncated: boolean
  editable: boolean
  not_editable_reason: string
}

export type GitFileContentResponse = {
  path: string
  content: string
  sha256: string
  line_ending: 'lf' | 'crlf'
  size_bytes: number
}

export type GitCommandResponse = {
  ok: boolean
  action: string
  summary: string
  stdout: string
  stderr: string
  status?: GitStatusResponse | null
}

export type GitCommitRef = {
  name: string
  kind: 'head' | 'branch' | 'remote' | 'tag'
}

export type GitHistoryCommit = {
  hash: string
  short_hash: string
  parents: string[]
  subject: string
  author_name: string
  author_email: string
  authored_at: string
  refs: GitCommitRef[]
  is_head: boolean
}

export type GitHistoryResponse = {
  commits: GitHistoryCommit[]
  has_more: boolean
}

export type GitCommitFileEntry = {
  path: string
  original_path?: string | null
  status: string
}

export type GitCommitDetailResponse = {
  hash: string
  short_hash: string
  parents: string[]
  subject: string
  body: string
  author_name: string
  author_email: string
  authored_at: string
  refs: GitCommitRef[]
  is_head: boolean
  files: GitCommitFileEntry[]
}

export type GitActionPayload = {
  action: 'stage' | 'unstage' | 'discard' | 'ignore' | 'untrack' | 'commit' | 'fetch' | 'pull' | 'push' | 'set_remote_url' | 'set_p4_config'
  vcs?: VcsProvider
  path?: string
  paths?: string[]
  scope?: GitDiffScope
  ignore_target?: GitIgnoreTarget
  all?: boolean
  message?: string
  remote_name?: string
  remote_url?: string
  p4_config?: PerforceConnectionConfig
}

function gitEndpoint(nodeId: string, suffix: string, query: Record<string, string>) {
  const params = new URLSearchParams()
  for (const [key, value] of Object.entries(query)) {
    if (value) params.set(key, value)
  }
  const qs = params.toString()
  const base = `/api/nodes/instances/${encodeURIComponent(nodeId)}/git/${suffix}`
  return qs ? `${base}?${qs}` : base
}

export async function getNodeGitStatus(
  nodeId: string,
  graphId = '',
  vcs: VcsProvider = 'auto',
): Promise<GitStatusResponse> {
  const query: Record<string, string> = { graph_id: graphId }
  if (vcs && vcs !== 'auto') query.vcs = vcs
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'status', query))
}

export async function getNodeGitDiff(
  nodeId: string,
  graphId: string,
  path: string,
  scope: GitDiffScope,
  vcs: VcsProvider = 'auto',
): Promise<GitDiffResponse> {
  const query: Record<string, string> = { graph_id: graphId, path, scope }
  if (vcs && vcs !== 'auto') query.vcs = vcs
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'diff', query))
}

export async function getNodeGitHistory(
  nodeId: string,
  graphId: string,
  options?: { limit?: number; skip?: number; vcs?: VcsProvider },
): Promise<GitHistoryResponse> {
  const query: Record<string, string> = {
    graph_id: graphId,
    limit: String(options?.limit ?? 80),
    skip: String(options?.skip ?? 0),
  }
  if (options?.vcs && options.vcs !== 'auto') query.vcs = options.vcs
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'history', query))
}

export async function getNodeGitCommitDetail(
  nodeId: string,
  graphId: string,
  commit: string,
  vcs: VcsProvider = 'auto',
): Promise<GitCommitDetailResponse> {
  const query: Record<string, string> = { graph_id: graphId, commit }
  if (vcs && vcs !== 'auto') query.vcs = vcs
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'commit', query))
}

export async function getNodeGitCommitDiff(
  nodeId: string,
  graphId: string,
  commit: string,
  path: string,
  originalPath = '',
  vcs: VcsProvider = 'auto',
): Promise<GitDiffResponse> {
  const query: Record<string, string> = {
    graph_id: graphId,
    commit,
    path,
    original_path: originalPath,
  }
  if (vcs && vcs !== 'auto') query.vcs = vcs
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'commit-diff', query))
}

export async function readNodeGitFile(
  nodeId: string,
  graphId: string,
  path: string,
  vcs: VcsProvider = 'auto',
): Promise<GitFileContentResponse> {
  const query: Record<string, string> = { graph_id: graphId, path }
  if (vcs && vcs !== 'auto') query.vcs = vcs
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'file', query))
}

export async function writeNodeGitFile(
  nodeId: string,
  graphId: string,
  payload: { path: string; content: string; expected_sha256: string; vcs?: VcsProvider },
): Promise<GitFileContentResponse> {
  const query: Record<string, string> = { graph_id: graphId }
  if (payload.vcs && payload.vcs !== 'auto') query.vcs = payload.vcs
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'file', query), {
    method: 'PUT',
    body: JSON.stringify(payload),
  })
}

export async function runNodeGitAction(
  nodeId: string,
  graphId: string,
  payload: GitActionPayload,
): Promise<GitCommandResponse> {
  const query: Record<string, string> = { graph_id: graphId }
  if (payload.vcs && payload.vcs !== 'auto') query.vcs = payload.vcs
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'action', query), {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

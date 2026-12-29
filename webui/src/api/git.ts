import { readActiveApiBase, requestApiJson } from './http'

export type GitDiffScope = 'unstaged' | 'staged' | 'untracked' | 'commit'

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
  action: 'stage' | 'unstage' | 'discard' | 'commit' | 'fetch' | 'pull' | 'push' | 'set_remote_url'
  path?: string
  paths?: string[]
  scope?: GitDiffScope
  all?: boolean
  message?: string
  remote_name?: string
  remote_url?: string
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

export async function getNodeGitStatus(nodeId: string, graphId = ''): Promise<GitStatusResponse> {
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'status', { graph_id: graphId }))
}

export async function getNodeGitDiff(
  nodeId: string,
  graphId: string,
  path: string,
  scope: GitDiffScope,
): Promise<GitDiffResponse> {
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'diff', { graph_id: graphId, path, scope }))
}

export async function getNodeGitHistory(
  nodeId: string,
  graphId: string,
  options?: { limit?: number; skip?: number },
): Promise<GitHistoryResponse> {
  return requestApiJson(
    readActiveApiBase(),
    gitEndpoint(nodeId, 'history', {
      graph_id: graphId,
      limit: String(options?.limit ?? 80),
      skip: String(options?.skip ?? 0),
    }),
  )
}

export async function getNodeGitCommitDetail(
  nodeId: string,
  graphId: string,
  commit: string,
): Promise<GitCommitDetailResponse> {
  return requestApiJson(
    readActiveApiBase(),
    gitEndpoint(nodeId, 'commit', { graph_id: graphId, commit }),
  )
}

export async function getNodeGitCommitDiff(
  nodeId: string,
  graphId: string,
  commit: string,
  path: string,
  originalPath = '',
): Promise<GitDiffResponse> {
  return requestApiJson(
    readActiveApiBase(),
    gitEndpoint(nodeId, 'commit-diff', {
      graph_id: graphId,
      commit,
      path,
      original_path: originalPath,
    }),
  )
}

export async function readNodeGitFile(
  nodeId: string,
  graphId: string,
  path: string,
): Promise<GitFileContentResponse> {
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'file', { graph_id: graphId, path }))
}

export async function writeNodeGitFile(
  nodeId: string,
  graphId: string,
  payload: { path: string; content: string; expected_sha256: string },
): Promise<GitFileContentResponse> {
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'file', { graph_id: graphId }), {
    method: 'PUT',
    body: JSON.stringify(payload),
  })
}

export async function runNodeGitAction(
  nodeId: string,
  graphId: string,
  payload: GitActionPayload,
): Promise<GitCommandResponse> {
  return requestApiJson(readActiveApiBase(), gitEndpoint(nodeId, 'action', { graph_id: graphId }), {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}

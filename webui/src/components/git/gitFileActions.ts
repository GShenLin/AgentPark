import type { GitIgnoreTarget, GitStatusEntry, ResolvedVcsProvider } from '../../api/git'

export type GitIgnoreRequest = {
  path: string
  target: GitIgnoreTarget
}

export type FileIgnoreCandidates = {
  filePath: string
  parentDir: string | null
  topDir: string | null
  extension: string | null
}

export type GitCopyKind = 'relative' | 'full' | 'name'

export function extractFileExtension(relPath: string): string | null {
  const normalized = relPath.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
  const fileName = normalized.split('/').pop() || ''
  if (!fileName || !fileName.includes('.')) return null
  const stripped = fileName.replace(/^\.+/, '')
  if (!stripped || !stripped.includes('.')) return null
  const ext = `.${stripped.slice(stripped.lastIndexOf('.') + 1)}`
  return ext.length > 1 ? ext : null
}

export function getFileIgnoreCandidates(relPath: string): FileIgnoreCandidates {
  const normalized = relPath.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
  const parts = normalized.split('/').filter(Boolean)
  const parentDir = parts.length > 1 ? parts.slice(0, -1).join('/') : null
  const topDir = parts.length > 2 ? (parts[0] ?? null) : null
  return {
    filePath: normalized,
    parentDir,
    topDir,
    extension: extractFileExtension(normalized),
  }
}

export function formatFolderHint(folderPath: string): string {
  const normalized = folderPath.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
  if (!normalized) return ''
  const parts = normalized.split('/').filter(Boolean)
  if (parts.length <= 1) return `${parts[0]}/`
  return `…/${parts[parts.length - 1]}/`
}

export function joinRepoPath(repoRoot: string, relPath: string): string {
  const root = String(repoRoot || '').trim()
  const rel = String(relPath || '').trim().replace(/^[/\\]+/, '')
  if (!root || !rel) return ''
  const useBackslash = root.includes('\\')
  const sep = useBackslash ? '\\' : '/'
  const cleanRoot = root.replace(/[/\\]+$/, '')
  const cleanRel = useBackslash ? rel.replace(/\//g, '\\') : rel.replace(/\\/g, '/')
  return `${cleanRoot}${sep}${cleanRel}`
}

export function collectFolderActionPaths(
  entries: GitStatusEntry[],
  dirPath: string,
  mode: 'stage' | 'unstage',
  vcs: ResolvedVcsProvider,
): string[] {
  const normalizedDir = dirPath.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
  if (!normalizedDir) return []
  const prefix = `${normalizedDir}/`
  const isGit = vcs === 'git'
  const paths: string[] = []
  for (const entry of entries) {
    if (!entry.path.startsWith(prefix)) continue
    if (mode === 'stage') {
      const eligible = isGit ? (entry.unstaged || entry.untracked || entry.conflicted) : entry.untracked
      if (eligible) paths.push(entry.path)
    } else if (isGit && entry.staged && !entry.conflicted) {
      paths.push(entry.path)
    }
  }
  return paths
}

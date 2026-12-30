import { describe, expect, it } from 'vitest'
import type { GitStatusEntry } from '../src/api/git'
import {
  collectFolderActionPaths,
  extractFileExtension,
  formatFolderHint,
  getFileIgnoreCandidates,
  joinRepoPath,
} from '../src/components/git/gitFileActions'

describe('gitFileActions', () => {
  it('computes file, parent folder, top folder, and extension ignore candidates', () => {
    expect(getFileIgnoreCandidates('.codex-attachments/1c4ee3f6-40c5/1000104138.jpg')).toEqual({
      filePath: '.codex-attachments/1c4ee3f6-40c5/1000104138.jpg',
      parentDir: '.codex-attachments/1c4ee3f6-40c5',
      topDir: '.codex-attachments',
      extension: '.jpg',
    })

    expect(getFileIgnoreCandidates('artifacts/preview.png')).toEqual({
      filePath: 'artifacts/preview.png',
      parentDir: 'artifacts',
      topDir: null,
      extension: '.png',
    })

    expect(getFileIgnoreCandidates('README.md')).toEqual({
      filePath: 'README.md',
      parentDir: null,
      topDir: null,
      extension: '.md',
    })
  })

  it('ignores extensionless dotfiles and Makefile while handling multi-dot names', () => {
    expect(extractFileExtension('.gitignore')).toBeNull()
    expect(extractFileExtension('.env')).toBeNull()
    expect(extractFileExtension('Makefile')).toBeNull()
    expect(extractFileExtension('.env.local')).toBe('.local')
    expect(extractFileExtension('archive.tar.gz')).toBe('.gz')
  })

  it('formats concise folder hints and joins platform-aware full paths', () => {
    expect(formatFolderHint('.codex-attachments')).toBe('.codex-attachments/')
    expect(formatFolderHint('.codex-attachments/1c4ee3f6')).toBe('…/1c4ee3f6/')
    expect(joinRepoPath('C:\\Project\\AgentPark', 'artifacts/intraday/preview.png')).toBe(
      'C:\\Project\\AgentPark\\artifacts\\intraday\\preview.png',
    )
    expect(joinRepoPath('/workspace/app/', 'src/main.ts')).toBe('/workspace/app/src/main.ts')
  })

  it('collects folder batch stage and unstage paths per VCS provider', () => {
    const entries: GitStatusEntry[] = [
      { path: 'dir/a.ts', index_status: '', worktree_status: 'M', staged: false, unstaged: true, untracked: false, conflicted: false },
      { path: 'dir/b.ts', index_status: '?', worktree_status: '?', staged: false, unstaged: false, untracked: true, conflicted: false },
      { path: 'dir/sub/c.ts', index_status: 'M', worktree_status: '', staged: true, unstaged: false, untracked: false, conflicted: false },
      { path: 'other/d.ts', index_status: '?', worktree_status: '?', staged: false, unstaged: false, untracked: true, conflicted: false },
    ]

    expect(collectFolderActionPaths(entries, 'dir', 'stage', 'git')).toEqual(['dir/a.ts', 'dir/b.ts'])
    expect(collectFolderActionPaths(entries, 'dir', 'unstage', 'git')).toEqual(['dir/sub/c.ts'])
    expect(collectFolderActionPaths(entries, 'dir', 'stage', 'svn')).toEqual(['dir/b.ts'])
    expect(collectFolderActionPaths(entries, 'dir', 'unstage', 'svn')).toEqual([])
  })
})

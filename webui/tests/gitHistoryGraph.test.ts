import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import { setLocale } from '../src/i18n'
import type { GitHistoryCommit } from '../src/api/git'
import NodeGitDialog from '../src/components/git/NodeGitDialog.vue'
import { buildGitHistoryGraph } from '../src/components/git/gitHistoryGraph'
import { parseFilePatches } from '../src/utils/responseMetadataDiff'

const getNodeGitStatusMock = vi.fn()
const getNodeGitDiffMock = vi.fn()
const getNodeGitHistoryMock = vi.fn()
const getNodeGitCommitDetailMock = vi.fn()
const getNodeGitCommitDiffMock = vi.fn()
const emitGraphMock = vi.fn()
const listGraphsMock = vi.fn()
const listNodeInstanceConfigsMock = vi.fn()
const listNodeSessionsMock = vi.fn()
const createNodeSessionMock = vi.fn()
const readSessionLiveMock = vi.fn()
const readSessionHistoryMock = vi.fn()

vi.mock('../src/api/git', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api/git')>(),
  getNodeGitStatus: (...args: unknown[]) => getNodeGitStatusMock(...args),
  getNodeGitDiff: (...args: unknown[]) => getNodeGitDiffMock(...args),
  getNodeGitHistory: (...args: unknown[]) => getNodeGitHistoryMock(...args),
  getNodeGitCommitDetail: (...args: unknown[]) => getNodeGitCommitDetailMock(...args),
  getNodeGitCommitDiff: (...args: unknown[]) => getNodeGitCommitDiffMock(...args),
}))

vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  emitGraph: (...args: unknown[]) => emitGraphMock(...args),
  listGraphs: (...args: unknown[]) => listGraphsMock(...args),
  listNodeInstanceConfigs: (...args: unknown[]) => listNodeInstanceConfigsMock(...args),
}))

vi.mock('../src/nodeSessionsApi', async importOriginal => ({
  ...await importOriginal<typeof import('../src/nodeSessionsApi')>(),
  listNodeSessions: (...args: unknown[]) => listNodeSessionsMock(...args),
  createNodeSession: (...args: unknown[]) => createNodeSessionMock(...args),
  readSessionLive: (...args: unknown[]) => readSessionLiveMock(...args),
  readSessionHistory: (...args: unknown[]) => readSessionHistoryMock(...args),
}))

function makeCommit(hash: string, parents: string[], overrides: Partial<GitHistoryCommit> = {}): GitHistoryCommit {
  return {
    hash,
    short_hash: hash.slice(0, 7),
    parents,
    subject: `Commit ${hash}`,
    author_name: 'Dev',
    author_email: 'dev@example.com',
    authored_at: '2026-12-29T10:00:00+08:00',
    refs: [],
    is_head: false,
    ...overrides,
  }
}

const disposers: (() => void)[] = []

beforeEach(() => {
  setLocale('zh-CN')
  window.localStorage.clear()
  getNodeGitStatusMock.mockReset().mockResolvedValue({
    is_repo: true,
    workspace_path: 'E:/Project/Demo',
    repo_root: 'E:/Project/Demo',
    branch: 'main',
    ahead: 0,
    behind: 0,
    merging: false,
    rebasing: false,
    node_working: false,
    remote_enabled: false,
    entries: [
      {
        path: 'src/app.ts',
        staged: false,
        unstaged: true,
        untracked: false,
        conflicted: false,
        index_status: '',
        worktree_status: 'M',
      },
    ],
  })
  getNodeGitDiffMock.mockReset().mockResolvedValue({
    path: 'src/app.ts',
    scope: 'unstaged',
    patch: 'diff --git a/src/app.ts b/src/app.ts\n--- a/src/app.ts\n+++ b/src/app.ts\n@@ -1,1 +1,1 @@\n-const a = 1\n+const a = 2\n',
    is_binary: false,
    truncated: false,
    editable: true,
  })
  getNodeGitHistoryMock.mockReset().mockResolvedValue({
    commits: [
      makeCommit('aaaa1111', ['bbbb2222', 'cccc3333'], {
        subject: 'Merge feat/tree into main',
        refs: [{ name: 'main', kind: 'head' }, { name: 'origin/main', kind: 'remote' }],
        is_head: true,
      }),
      makeCommit('cccc3333', ['dddd4444'], {
        subject: 'Add git graph view',
        refs: [{ name: 'feat/tree', kind: 'branch' }],
      }),
      makeCommit('bbbb2222', ['dddd4444'], {
        subject: 'Update docs',
      }),
      makeCommit('dddd4444', [], {
        subject: 'Initial commit',
        refs: [{ name: 'v0.1.0', kind: 'tag' }],
      }),
    ],
    has_more: true,
  })
  getNodeGitCommitDetailMock.mockReset().mockResolvedValue({
    hash: 'cccc3333',
    short_hash: 'cccc333',
    parents: ['dddd4444'],
    subject: 'Add git graph view',
    body: 'Render branch lanes in left sidebar.',
    author_name: 'Dev',
    author_email: 'dev@example.com',
    authored_at: '2026-12-29T09:00:00+08:00',
    refs: [{ name: 'feat/tree', kind: 'branch' }],
    is_head: false,
    files: [
      { path: 'src/tree.ts', status: 'A' },
      { path: 'src/app.ts', status: 'M' },
    ],
  })
  getNodeGitCommitDiffMock.mockReset().mockResolvedValue({
    path: 'src/tree.ts',
    scope: 'commit',
    patch: 'diff --git a/src/tree.ts b/src/tree.ts\n--- /dev/null\n+++ b/src/tree.ts\n@@ -0,0 +1,2 @@\n+export function buildTree() {\n+  return []\n+}\n',
    is_binary: false,
    truncated: false,
    editable: false,
    not_editable_reason: 'readonly_commit',
  })
  emitGraphMock.mockReset().mockResolvedValue({ ok: true, queued: true })
  listGraphsMock.mockReset().mockResolvedValue([{ id: 'g1', name: '项目一' }])
  listNodeInstanceConfigsMock.mockReset().mockResolvedValue({
    nodes: [{ node_id: 'agent-a', DisplayName: '主智能体', type_id: 'agent_node' }],
  })
  listNodeSessionsMock.mockReset().mockResolvedValue({ sessions: [] })
  createNodeSessionMock.mockReset().mockResolvedValue({
    id: 'sess-hist-1',
    title: '历史提交分析',
    created_at: '2026-01-01',
    archived: false,
    title_source: null,
    processing: false,
    unread_completion_id: null,
    read_completion_cursor: null,
  })
  readSessionLiveMock.mockReset().mockResolvedValue({
    history_version: 'v1',
    unread_completion_id: null,
    active_turn_id: '',
    node_state: 'idle',
    live_message: '',
    thinking_message: '',
    activity_blocks: [],
  })
  readSessionHistoryMock.mockReset().mockResolvedValue([])
})

afterEach(() => {
  disposers.splice(0).forEach(dispose => dispose())
  document.body.replaceChildren()
  vi.restoreAllMocks()
})

async function flushPromises() {
  await nextTick()
  await Promise.resolve()
  await Promise.resolve()
  await Promise.resolve()
  await nextTick()
}

describe('buildGitHistoryGraph lane layout', () => {
  it('keeps main branch on lane 0 across a branch-and-merge diamond and preserves row boundary continuity', () => {
    const commits = [
      makeCommit('m1', ['a1', 'b1'], { is_head: true }),
      makeCommit('b1', ['base']),
      makeCommit('a1', ['base']),
      makeCommit('base', ['root']),
      makeCommit('root', []),
    ]

    const { rows, maxLaneCount } = buildGitHistoryGraph(commits)
    expect(maxLaneCount).toBe(2)
    expect(rows.map(row => row.lane)).toEqual([0, 1, 0, 0, 0])
    expect(rows[0]!.isMerge).toBe(true)
    expect(rows[1]!.isMerge).toBe(false)

    // Geometric continuity invariant: every outgoing toLane set must equal the next row's incoming fromLane set
    for (let i = 0; i < rows.length - 1; i += 1) {
      const outgoingTargets = new Set(rows[i]!.outgoing.map(seg => seg.toLane))
      const nextIncomingSources = new Set(rows[i + 1]!.incoming.map(seg => seg.fromLane))
      expect(nextIncomingSources).toEqual(outgoingTargets)
    }
  })

  it('handles parallel tips and orphan roots with continuous connectors', () => {
    const commits = [
      makeCommit('tip1', ['shared']),
      makeCommit('tip2', ['shared']),
      makeCommit('shared', []),
    ]
    const { rows, maxLaneCount } = buildGitHistoryGraph(commits)
    expect(maxLaneCount).toBe(2)
    expect(rows.map(row => row.lane)).toEqual([0, 1, 0])
    for (let i = 0; i < rows.length - 1; i += 1) {
      const outgoingTargets = new Set(rows[i]!.outgoing.map(seg => seg.toLane))
      const nextIncomingSources = new Set(rows[i + 1]!.incoming.map(seg => seg.fromLane))
      expect(nextIncomingSources).toEqual(outgoingTargets)
    }
  })
})

describe('NodeGitDialog left History Tree & Commit Inspector', () => {
  it('renders commit graph in left sidebar, inspects commit diff on click, and supports Ask AI on commit diff', async () => {
    const host = document.createElement('div')
    document.body.append(host)
    const app = createApp({
      setup() {
        return () => h(NodeGitDialog, {
          nodeId: 'agent-a',
          graphId: 'g1',
          nodeName: '主智能体',
        })
      },
    })
    app.mount(host)
    disposers.push(() => app.unmount())
    await flushPromises()

    const historyRows = Array.from(document.body.querySelectorAll<HTMLElement>('.git-history-row'))
    expect(historyRows.length).toBe(4)
    expect(historyRows[0]!.textContent).toContain('Merge feat/tree into main')
    expect(historyRows[0]!.textContent).toContain('main')
    expect(historyRows[0]!.textContent).toContain('origin/main')
    expect(historyRows[0]!.querySelector('svg.git-history-svg')).not.toBeNull()

    // Click second commit (cccc3333)
    historyRows[1]!.click()
    await flushPromises()

    expect(getNodeGitCommitDetailMock).toHaveBeenCalledWith('agent-a', 'g1', 'cccc3333', 'git')
    expect(getNodeGitCommitDiffMock).toHaveBeenCalledWith('agent-a', 'g1', 'cccc3333', 'src/tree.ts', '', 'git')

    const commitPane = document.body.querySelector<HTMLElement>('.git-commit-pane')
    expect(commitPane).not.toBeNull()
    expect(commitPane!.textContent).toContain('Add git graph view')
    expect(commitPane!.textContent).toContain('Render branch lanes in left sidebar.')
    expect(commitPane!.querySelectorAll('.git-commit-file-chip').length).toBe(2)

    // Right-click a modified line in the commit diff -> Ask AI works on historical commit diffs too!
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: true,
      rangeCount: 0,
      toString: () => '',
      removeAllRanges: () => {},
      addRange: () => {},
    } as unknown as Selection)

    const diffCell = commitPane!.querySelector<HTMLElement>('[data-diff-row-index="0"] [data-diff-side="after"]')!
    expect(diffCell).not.toBeNull()
    const ctxEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 200, clientY: 200 })
    diffCell.dispatchEvent(ctxEvent)
    await nextTick()
    expect(ctxEvent.defaultPrevented).toBe(true)

    const menuItems = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.selection-menu button'))
    expect(menuItems.map(btn => btn.textContent?.trim())).toEqual(['发送给智能体', '复制'])
    menuItems[0]!.click()

    const sidePanel = await vi.waitFor(() => {
      const el = document.body.querySelector<HTMLElement>('.git-dialog .selection-side-chat')
      expect(el).not.toBeNull()
      return el!
    }, { timeout: 4000 })
    await flushPromises()
    expect(sidePanel.querySelector('.selection-excerpt-code-label')?.textContent?.trim()).toBe('src/tree.ts · L1-L3')

    // Click working-tree file on the left -> switches back to working-tree Diff / Edit pane
    document.body.querySelector<HTMLElement>('.git-file-row')!.click()
    await flushPromises()
    expect(document.body.querySelector('.git-commit-pane')).toBeNull()
    expect(document.body.querySelector('.git-mode-switch')).not.toBeNull()
  })

  it('switches VCS between Git, SVN, and Perforce from header switcher and opens P4 config dialog', async () => {
    getNodeGitStatusMock.mockImplementation((_nodeId: string, _graphId: string, vcs = 'auto') => {
      if (vcs === 'svn') {
        return Promise.resolve({
          vcs: 'svn',
          available_vcs: ['git', 'svn'],
          is_repo: true,
          workspace_path: 'E:/Project/Demo',
          repo_root: 'E:/Project/Demo',
          branch: 'trunk',
          upstream: 'https://svn.example.com/repo/trunk',
          ahead: 0,
          behind: 0,
          detached: false,
          has_commits: true,
          merging: false,
          rebasing: false,
          remote_name: 'r42',
          remote_url: 'https://svn.example.com/repo/trunk',
          entries: [
            {
              path: 'src/app.ts',
              staged: true,
              unstaged: false,
              untracked: false,
              conflicted: false,
              index_status: 'M',
              worktree_status: '',
            },
          ],
        })
      }
      if (vcs === 'perforce') {
        return Promise.resolve({
          vcs: 'perforce',
          available_vcs: ['git', 'svn'],
          is_repo: false,
          workspace_path: 'E:/Project/Demo',
          repo_root: '',
          branch: '',
          upstream: '',
          ahead: 0,
          behind: 0,
          detached: false,
          has_commits: false,
          merging: false,
          rebasing: false,
          entries: [],
          p4_config: { p4port: 'ssl:p4:1666', p4user: 'dev', p4client: '' },
          unavailable_reason: 'not_p4_workspace',
        })
      }
      return Promise.resolve({
        vcs: 'git',
        available_vcs: ['git', 'svn'],
        is_repo: true,
        workspace_path: 'E:/Project/Demo',
        repo_root: 'E:/Project/Demo',
        branch: 'main',
        upstream: '',
        ahead: 0,
        behind: 0,
        detached: false,
        has_commits: true,
        merging: false,
        rebasing: false,
        entries: [],
      })
    })

    const host = document.createElement('div')
    document.body.append(host)
    const app = createApp({
      setup() {
        return () => h(NodeGitDialog, {
          nodeId: 'agent-a',
          graphId: 'g1',
          nodeName: '主智能体',
        })
      },
    })
    app.mount(host)
    disposers.push(() => app.unmount())
    await flushPromises()

    const vcsButtons = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.git-vcs-btn'))
    expect(vcsButtons.map(b => b.dataset.vcsOption)).toEqual(['git', 'svn', 'perforce'])
    expect(vcsButtons[0]!.getAttribute('aria-pressed')).toBe('true')

    // Switch to SVN
    vcsButtons[1]!.click()
    await flushPromises()
    expect(getNodeGitStatusMock).toHaveBeenCalledWith('agent-a', 'g1', 'svn')
    expect(document.body.querySelector('.git-dialog-title-row h2')?.textContent).toBe('SVN 工作区')
    expect(document.body.querySelector('.git-branch-pill')?.textContent).toContain('trunk · r42')

    // Switch to Perforce -> shows P4 Config button even before connected, and opens overlay on click
    vcsButtons[2]!.click()
    await flushPromises()
    expect(getNodeGitStatusMock).toHaveBeenCalledWith('agent-a', 'g1', 'perforce')
    expect(document.body.querySelector('.git-dialog-title-row h2')?.textContent).toBe('Perforce 工作区')
    const p4Btn = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.git-dialog-toolbar button'))
      .find(btn => btn.textContent?.includes('P4 连接配置'))
    expect(p4Btn).not.toBeUndefined()
    p4Btn!.click()
    await nextTick()
    expect(document.body.querySelector<HTMLInputElement>('#git-p4-port-input')?.value).toBe('ssl:p4:1666')
  })

  it('resizes sidebar width and commit files height by dragging resizer handles and resets on double-click', async () => {
    const host = document.createElement('div')
    document.body.append(host)
    const app = createApp({
      setup() {
        return () => h(NodeGitDialog, {
          nodeId: 'agent-a',
          graphId: 'g1',
          nodeName: '主智能体',
        })
      },
    })
    app.mount(host)
    disposers.push(() => app.unmount())
    await flushPromises()

    // Drag vertical sidebar resizer right by +120px
    const body = document.body.querySelector<HTMLElement>('.git-workspace-body')!
    const colResizer = document.body.querySelector<HTMLElement>('.git-pane-resizer-col')!
    expect(colResizer).not.toBeNull()
    expect(body.style.getPropertyValue('--git-sidebar-width')).toBe('310px')

    colResizer.dispatchEvent(new PointerEvent('pointerdown', { clientX: 310, bubbles: true, cancelable: true }))
    window.dispatchEvent(new PointerEvent('pointermove', { clientX: 430 }))
    window.dispatchEvent(new PointerEvent('pointerup'))
    await nextTick()
    expect(body.style.getPropertyValue('--git-sidebar-width')).toBe('430px')
    expect(window.localStorage.getItem('agentpark:git-sidebar-width')).toBe('430')

    colResizer.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }))
    await nextTick()
    expect(body.style.getPropertyValue('--git-sidebar-width')).toBe('310px')

    // Click a commit and drag the horizontal commit-files resizer down by +90px
    document.body.querySelectorAll<HTMLElement>('.git-history-row')[1]!.click()
    await flushPromises()
    const filesList = document.body.querySelector<HTMLElement>('.git-commit-files')!
    const rowResizer = document.body.querySelector<HTMLElement>('.git-commit-pane .git-pane-resizer-row')!
    expect(rowResizer).not.toBeNull()
    expect(filesList.style.maxHeight).toBe('104px')

    rowResizer.dispatchEvent(new PointerEvent('pointerdown', { clientY: 200, bubbles: true, cancelable: true }))
    window.dispatchEvent(new PointerEvent('pointermove', { clientY: 290 }))
    window.dispatchEvent(new PointerEvent('pointerup'))
    await nextTick()
    expect(filesList.style.maxHeight).toBe('194px')
    expect(window.localStorage.getItem('agentpark:git-commit-files-height')).toBe('194')

    rowResizer.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }))
    await nextTick()
    expect(filesList.style.maxHeight).toBe('104px')
  })
})

describe('SVN unified diff parsing', () => {
  it('skips SVN Index and === preamble lines instead of emitting a duplicate patch block', () => {
    const svnPatch = [
      'Index: Source/MF/Private/Gameplay/Actor/HeroPlayerController.cpp',
      '===================================================================',
      '--- Source/MF/Private/Gameplay/Actor/HeroPlayerController.cpp\t(revision 16529)',
      '+++ Source/MF/Private/Gameplay/Actor/HeroPlayerController.cpp\t(revision 16530)',
      '@@ -4,3 +4,4 @@',
      ' #include "A.h"',
      '+#include "B.h"',
      ' #include "C.h"',
    ].join('\n')

    const parsed = parseFilePatches(svnPatch, 'Source/MF/Private/Gameplay/Actor/HeroPlayerController.cpp')
    expect(parsed.length).toBe(1)
    expect(parsed[0]!.path).toBe('Source/MF/Private/Gameplay/Actor/HeroPlayerController.cpp')
    expect(parsed[0]!.hunks.length).toBe(1)
    expect(parsed[0]!.hunks[0]!.hasLineNumbers).toBe(true)
  })
})

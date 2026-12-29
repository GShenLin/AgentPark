import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import { setLocale } from '../src/i18n'
import NodeGitDialog from '../src/components/git/NodeGitDialog.vue'
import {
  extractModifiedBlockRows,
  formatDiffRowsAsUnified,
  inferCodeLanguageFromPath,
} from '../src/components/git/gitDiffSelection'
import { parseFilePatches } from '../src/utils/responseMetadataDiff'

const getNodeGitStatusMock = vi.fn()
const getNodeGitDiffMock = vi.fn()
const getNodeGitHistoryMock = vi.fn()
const readNodeGitFileMock = vi.fn()
const emitGraphMock = vi.fn()
const listGraphsMock = vi.fn()
const listNodeInstanceConfigsMock = vi.fn()
const listNodeSessionsMock = vi.fn()
const createNodeSessionMock = vi.fn()
const readSessionLiveMock = vi.fn()
const readSessionHistoryMock = vi.fn()
const copyTextMock = vi.fn()

vi.mock('../src/api/git', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api/git')>(),
  getNodeGitStatus: (...args: unknown[]) => getNodeGitStatusMock(...args),
  getNodeGitDiff: (...args: unknown[]) => getNodeGitDiffMock(...args),
  getNodeGitHistory: (...args: unknown[]) => getNodeGitHistoryMock(...args),
  readNodeGitFile: (...args: unknown[]) => readNodeGitFileMock(...args),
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

vi.mock('../src/clipboard', () => ({
  copyText: (...args: unknown[]) => copyTextMock(...args),
}))

const SAMPLE_PATCH = [
  'diff --git a/Source/MyWidget.h b/Source/MyWidget.h',
  '--- a/Source/MyWidget.h',
  '+++ b/Source/MyWidget.h',
  '@@ -34,5 +34,9 @@ class FMyWidget {',
  ' \tvoid KeepBefore();',
  '-\tvoid OldDeactivate();',
  '+\t/** 卸载输入预处理器 */',
  '+\tvoid Deactivate(bool bKeepReleaseGuard);',
  '+',
  '+\tbool bActive = false;',
  ' \tvoid KeepMiddle();',
  '-\tint OldValue = 1;',
  '+\tint NewValue = 2;',
  ' \tvoid KeepAfter();',
].join('\n')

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
        path: 'Source/MyWidget.h',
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
    path: 'Source/MyWidget.h',
    scope: 'unstaged',
    patch: SAMPLE_PATCH,
    is_binary: false,
    truncated: false,
    editable: true,
  })
  getNodeGitHistoryMock.mockReset().mockResolvedValue({
    commits: [],
    has_more: false,
  })
  readNodeGitFileMock.mockReset().mockResolvedValue({
    path: 'Source/MyWidget.h',
    content: 'line 1\nvoid Deactivate(bool bKeepReleaseGuard);\nbool bActive = false;\n',
    sha256: 'abc123',
    line_ending: 'lf',
  })
  emitGraphMock.mockReset().mockResolvedValue({ ok: true, queued: true })
  listGraphsMock.mockReset().mockResolvedValue([{ id: 'g1', name: '项目一' }])
  listNodeInstanceConfigsMock.mockReset().mockResolvedValue({
    nodes: [
      { node_id: 'agent-a', DisplayName: '主智能体', type_id: 'agent_node' },
      { node_id: 'agent-b', DisplayName: '代码评审', type_id: 'agent_node' },
    ],
  })
  listNodeSessionsMock.mockReset().mockResolvedValue({ sessions: [] })
  createNodeSessionMock.mockReset().mockResolvedValue({
    id: 'sess-git-1',
    title: '代码分析',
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
  copyTextMock.mockReset().mockResolvedValue(undefined)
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

function mountGitDialog(onClose = vi.fn()) {
  const host = document.createElement('div')
  document.body.append(host)
  const app = createApp({
    setup() {
      return () => h(NodeGitDialog, {
        nodeId: 'agent-a',
        graphId: 'g1',
        nodeName: '主智能体',
        onClose,
      })
    },
  })
  app.mount(host)
  disposers.push(() => app.unmount())
  return { host, onClose }
}

describe('gitDiffSelection helpers', () => {
  it('infers code language from file path extensions', () => {
    expect(inferCodeLanguageFromPath('Source/MyWidget.h')).toBe('cpp')
    expect(inferCodeLanguageFromPath('webui/src/App.vue')).toBe('vue')
    expect(inferCodeLanguageFromPath('scripts/deploy.py')).toBe('python')
    expect(inferCodeLanguageFromPath('Dockerfile')).toBe('dockerfile')
    expect(inferCodeLanguageFromPath('README')).toBe('')
  })

  it('extracts only the contiguous modified block when clicking inside a hunk with multiple change blocks', () => {
    const patches = parseFilePatches(SAMPLE_PATCH, 'Source/MyWidget.h')
    const hunk = patches[0]!.hunks[0]!

    // Row 1..4 is the first modified block (before: OldDeactivate, after: lines 35..38)
    const firstBlock = extractModifiedBlockRows(hunk, 2)
    const formattedFirst = formatDiffRowsAsUnified(firstBlock)
    expect(formattedFirst.lineLabel).toBe('L35-L38')
    expect(formattedFirst.text).toBe([
      '-\tvoid OldDeactivate();',
      '+\t/** 卸载输入预处理器 */',
      '+\tvoid Deactivate(bool bKeepReleaseGuard);',
      '+',
      '+\tbool bActive = false;',
    ].join('\n'))

    // Row 6 is the second separate modified block (OldValue -> NewValue)
    const secondBlock = extractModifiedBlockRows(hunk, 6)
    const formattedSecond = formatDiffRowsAsUnified(secondBlock)
    expect(formattedSecond.lineLabel).toBe('L40')
    expect(formattedSecond.text).toBe([
      '-\tint OldValue = 1;',
      '+\tint NewValue = 2;',
    ].join('\n'))

    // Row 0 is a context row -> falls back to the entire hunk
    const contextFallback = extractModifiedBlockRows(hunk, 0)
    expect(contextFallback.length).toBe(hunk.rows.length)
  })
})

describe('NodeGitDialog Ask AI integration', () => {
  it('right-clicking a modified block opens Ask AI menu and right-side SelectionSideChatPanel with fenced diff block', async () => {
    const { onClose } = mountGitDialog()
    await flushPromises()

    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: true,
      rangeCount: 0,
      toString: () => '',
      removeAllRanges: () => {},
      addRange: () => {},
    } as unknown as Selection)

    // Right-click on row 2 (inside the first modified block L35-L38)
    const targetRow = document.body.querySelector<HTMLElement>('[data-diff-row-index="2"] [data-diff-side="after"]')!
    expect(targetRow).not.toBeNull()
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 240, clientY: 180 })
    targetRow.dispatchEvent(event)
    await nextTick()

    expect(event.defaultPrevented).toBe(true)
    const menuItems = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.selection-menu button'))
    expect(menuItems.map(item => item.textContent?.trim())).toEqual(['发送给智能体', '复制'])

    menuItems[0]!.click()
    const sidePanel = await vi.waitFor(() => {
      const el = document.body.querySelector<HTMLElement>('.git-dialog .selection-side-chat')
      expect(el).not.toBeNull()
      return el!
    }, { timeout: 4000 })
    await flushPromises()
    expect(sidePanel.querySelector('.selection-excerpt-code-label')?.textContent?.trim()).toBe('Source/MyWidget.h · L35-L38')
    expect(sidePanel.querySelector('.selection-default-prompt')?.textContent).toBe('解释一下这段代码修改')

    // Switch target agent to agent-b and send with custom prompt
    const selects = Array.from(sidePanel.querySelectorAll<HTMLSelectElement>('select'))
    selects[0]!.value = 'agent-b'
    selects[0]!.dispatchEvent(new Event('change'))
    await flushPromises()

    const textbox = sidePanel.querySelector<HTMLElement>('.selection-prompt-input')!
    textbox.textContent = '帮我看下这里有没有生命周期问题'
    textbox.dispatchEvent(new Event('input'))
    await nextTick()
    textbox.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()

    expect(createNodeSessionMock).toHaveBeenCalledWith({ graphId: 'g1', nodeId: 'agent-b' })
    expect(emitGraphMock).toHaveBeenCalledWith(
      'g1',
      'agent-b',
      [
        '`Source/MyWidget.h` (L35-L38)',
        '```diff',
        '-\tvoid OldDeactivate();',
        '+\t/** 卸载输入预处理器 */',
        '+\tvoid Deactivate(bool bKeepReleaseGuard);',
        '+',
        '+\tbool bActive = false;',
        '```',
        '',
        '帮我看下这里有没有生命周期问题',
      ].join('\n'),
      'sess-git-1',
      expect.any(String),
    )

    // Escape closes the side chat first without closing the whole Git dialog
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
    await nextTick()
    expect(document.body.querySelector('.git-dialog .selection-side-chat')).toBeNull()
    expect(onClose).not.toHaveBeenCalled()
  })

  it('quotes only the selected right-side code lines without leaking left-column text when a selection exists', async () => {
    mountGitDialog()
    await flushPromises()

    const startCode = document.body.querySelector<HTMLElement>('[data-diff-row-index="1"] [data-diff-side="after"] code')!
    const endCode = document.body.querySelector<HTMLElement>('[data-diff-row-index="4"] [data-diff-side="after"] code')!
    const range = document.createRange()
    range.setStart(startCode.firstChild!, 1)
    range.setEnd(endCode.firstChild!, endCode.textContent!.length)

    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => range,
      toString: () => 'selected',
      removeAllRanges: () => {},
      addRange: () => {},
    } as unknown as Selection)

    // Clicking an after line with active selection should NOT trigger inline editing
    endCode.closest<HTMLElement>('[data-diff-side="after"]')!.click()
    await flushPromises()
    expect(document.body.querySelector('.inline-line-editor')).toBeNull()

    // Right-clicking should quote the selected after-side code only (no OldDeactivate from left column)
    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 240, clientY: 180 })
    endCode.dispatchEvent(event)
    await nextTick()
    expect(event.defaultPrevented).toBe(true)

    const menuItems = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.selection-menu button'))
    menuItems[0]!.click()
    const sidePanel = await vi.waitFor(() => {
      const el = document.body.querySelector<HTMLElement>('.git-dialog .selection-side-chat')
      expect(el).not.toBeNull()
      return el!
    }, { timeout: 4000 })
    await flushPromises()
    expect(sidePanel.querySelector('.selection-excerpt-code-label')?.textContent?.trim()).toBe('Source/MyWidget.h · L35-L38')
    expect(sidePanel.querySelector('.selection-default-prompt')?.textContent).toBe('解释一下这段代码')

    const textbox = sidePanel.querySelector<HTMLElement>('.selection-prompt-input')!
    textbox.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()

    expect(emitGraphMock).toHaveBeenCalledWith(
      'g1',
      'agent-a',
      [
        '`Source/MyWidget.h` (L35-L38)',
        '```cpp',
        '/** 卸载输入预处理器 */',
        '\tvoid Deactivate(bool bKeepReleaseGuard);',
        '',
        '\tbool bActive = false;',
        '```',
        '',
        '解释一下这段代码',
      ].join('\n'),
      'sess-git-1',
      expect.any(String),
    )
  })

  it('supports Ask AI for selected text in full edit mode while preserving native menu when unselected', async () => {
    mountGitDialog()
    await flushPromises()

    const editTab = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.git-mode-btn'))[1]!
    editTab.click()
    await flushPromises()

    const textarea = document.body.querySelector<HTMLTextAreaElement>('textarea.git-editor-textarea')!
    expect(textarea).not.toBeNull()

    // Without selection: native context menu is preserved
    textarea.setSelectionRange(0, 0)
    const noSelEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 100, clientY: 100 })
    textarea.dispatchEvent(noSelEvent)
    await nextTick()
    expect(noSelEvent.defaultPrevented).toBe(false)
    expect(document.body.querySelector('.selection-menu')).toBeNull()

    // With selection on lines 2-3: opens Ask AI menu with selected lines
    const start = textarea.value.indexOf('void Deactivate')
    const end = textarea.value.indexOf('false;') + 'false;'.length
    textarea.setSelectionRange(start, end)
    const selEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 120, clientY: 120 })
    textarea.dispatchEvent(selEvent)
    await nextTick()
    expect(selEvent.defaultPrevented).toBe(true)

    const menuItems = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.selection-menu button'))
    menuItems[1]!.click()
    await flushPromises()
    expect(copyTextMock).toHaveBeenCalledWith('void Deactivate(bool bKeepReleaseGuard);\nbool bActive = false;')
  })
})

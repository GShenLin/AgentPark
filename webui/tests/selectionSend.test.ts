import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, provide, ref } from 'vue'
import { setLocale } from '../src/i18n'
import MessageSelectionSendHost from '../src/components/MessageSelectionSendHost.vue'
import SelectionPromptEditor from '../src/components/SelectionPromptEditor.vue'
import SelectionSideChatPanel from '../src/components/SelectionSideChatPanel.vue'
import {
  composeSelectionMessage,
  isMobileSelectionMenuEnvironment,
  isTouchInitiatedContextMenu,
  readSelectionFromContainer,
  SelectionSideChatOpenKey,
  type SelectionSideChatRequest,
} from '../src/components/selectionSend'
import { mobileWorkspaceKey } from '../src/mobile/mobileWorkspaceContext'

const emitGraphMock = vi.fn()
const listGraphsMock = vi.fn()
const listNodeInstanceConfigsMock = vi.fn()
const listNodeSessionsMock = vi.fn()
const createNodeSessionMock = vi.fn()
const readSessionLiveMock = vi.fn()
const readSessionHistoryMock = vi.fn()
const copyTextMock = vi.fn()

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

const disposers: (() => void)[] = []

beforeEach(() => {
  setLocale('zh-CN')
  window.localStorage.clear()
  emitGraphMock.mockReset().mockResolvedValue({ ok: true, queued: true })
  listGraphsMock.mockReset().mockResolvedValue([{ id: 'g1', name: '项目一' }])
  listNodeInstanceConfigsMock.mockReset().mockResolvedValue({
    nodes: [
      { node_id: 'agent-a', DisplayName: '主智能体', type_id: 'agent_node' },
      { node_id: 'agent-b', DisplayName: '翻译助手', type_id: 'agent_node' },
    ],
  })
  listNodeSessionsMock.mockReset().mockResolvedValue({
    sessions: [
      { id: 'sess-1', title: '默认会话', created_at: '2026-01-01', archived: false, title_source: null, processing: false, unread_completion_id: null, read_completion_cursor: null },
    ],
  })
  createNodeSessionMock.mockReset().mockResolvedValue({
    id: 'sess-side-1', title: '划词对话', created_at: '2026-01-01', archived: false, title_source: null, processing: false, unread_completion_id: null, read_completion_cursor: null,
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
  readSessionHistoryMock.mockReset().mockResolvedValue([
    { id: 'm1', role: 'user', parts: [{ type: 'text', text: '> Preparing parallel updates\n\n翻译一下这段话' }] },
    { id: 'm2', role: 'assistant', parts: [{ type: 'text', text: '正在准备对这三个位置进行并行更新。' }] },
  ])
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

describe('selectionSend utilities', () => {
  it('uses default prompt when custom prompt is blank and overrides when typed', () => {
    expect(composeSelectionMessage('Hello world', '', '翻译一下这段话')).toBe('> Hello world\n\n翻译一下这段话')
    expect(composeSelectionMessage('Line 1\nLine 2', '   ', '翻译一下这段话')).toBe('> Line 1\n> Line 2\n\n翻译一下这段话')
    expect(composeSelectionMessage('Hello world', '解释一下这段报错', '翻译一下这段话')).toBe('> Hello world\n\n解释一下这段报错')
  })

  it('formats code excerpts as fenced markdown blocks preserving indentation and escaping backticks', () => {
    expect(
      composeSelectionMessage(
        '\n  const x = 1\n  return x\n',
        '',
        '解释一下这段代码',
        { kind: 'code', code: { filePath: 'src/demo.ts', lineLabel: 'L10-L11', language: 'ts' } },
      ),
    ).toBe('`src/demo.ts` (L10-L11)\n```ts\n  const x = 1\n  return x\n```\n\n解释一下这段代码')

    expect(
      composeSelectionMessage(
        '```ts\nconst a = 1\n```',
        '检查这段 markdown',
        '解释一下这段代码',
        { kind: 'code', code: { filePath: 'README.md', lineLabel: 'L1-L3', language: 'markdown' } },
      ),
    ).toBe('`README.md` (L1-L3)\n````markdown\n```ts\nconst a = 1\n```\n````\n\n检查这段 markdown')
  })

  it('reads selected text only when selection is inside the target container', () => {
    const feed = document.createElement('div')
    const outside = document.createElement('div')
    feed.textContent = 'Inside message text'
    outside.textContent = 'Outside text'
    document.body.append(feed, outside)

    const range = document.createRange()
    range.selectNodeContents(feed.firstChild!)
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => range,
      toString: () => '  Inside message text  ',
    } as unknown as Selection)
    expect(readSelectionFromContainer(feed)).toBe('Inside message text')
    expect(readSelectionFromContainer(outside)).toBe('')
  })

  it('distinguishes touch-initiated contextmenu events from mouse/keyboard contextmenu events', () => {
    const idle = { active: false, lastEndedAt: 0 }
    const touchPointerEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
    Object.defineProperty(touchPointerEvent, 'pointerType', { value: 'touch' })
    expect(isTouchInitiatedContextMenu(touchPointerEvent, idle, 2000)).toBe(true)

    const mousePointerEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
    Object.defineProperty(mousePointerEvent, 'pointerType', { value: 'mouse' })
    expect(isTouchInitiatedContextMenu(mousePointerEvent, { active: true, lastEndedAt: 1900 }, 2000)).toBe(false)

    const touchCapabilitiesEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
    Object.defineProperty(touchCapabilitiesEvent, 'sourceCapabilities', { value: { firesTouchEvents: true } })
    expect(isTouchInitiatedContextMenu(touchCapabilitiesEvent, idle, 2000)).toBe(true)

    const plainEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true })
    expect(isTouchInitiatedContextMenu(plainEvent, { active: true, lastEndedAt: 0 }, 2000)).toBe(true)
    expect(isTouchInitiatedContextMenu(plainEvent, { active: false, lastEndedAt: 1500 }, 2000)).toBe(true)
    expect(isTouchInitiatedContextMenu(plainEvent, { active: false, lastEndedAt: 500 }, 2000)).toBe(false)
    expect(isTouchInitiatedContextMenu(plainEvent, idle, 2000)).toBe(false)
  })

  it('detects mobile and touch-only environments where selection context menus must stay disabled', () => {
    const fineHover = () => ({ matches: false })
    const coarseNoHover = (query: string) => ({ matches: query === '(hover: none) and (pointer: coarse)' })

    expect(isMobileSelectionMenuEnvironment({
      userAgent: 'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 AgentParkAndroid/0.4.14',
      matchMedia: fineHover,
    })).toBe(true)
    expect(isMobileSelectionMenuEnvironment({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148',
      matchMedia: fineHover,
    })).toBe(true)
    expect(isMobileSelectionMenuEnvironment({
      userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36',
      matchMedia: coarseNoHover,
    })).toBe(true)
    expect(isMobileSelectionMenuEnvironment({
      userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36',
      matchMedia: fineHover,
    })).toBe(false)
  })
})

describe('SelectionPromptEditor', () => {
  it('shows highlighted excerpt and gray default prompt, hides default on input/IME, and submits on Enter', async () => {
    const model = ref('')
    const onSubmit = vi.fn()
    const host = document.createElement('div')
    document.body.append(host)
    const app = createApp({
      setup() {
        return () => h(SelectionPromptEditor, {
          selectedText: 'Scanned across the file set',
          modelValue: model.value,
          defaultPrompt: '翻译一下这段话',
          'onUpdate:modelValue': (value: string) => { model.value = value },
          onSubmit,
        })
      },
    })
    app.mount(host)
    disposers.push(() => app.unmount())
    await nextTick()

    expect(host.querySelector('.selection-excerpt-text')?.textContent).toBe('Scanned across the file set')
    expect(host.querySelector('.selection-default-prompt')?.textContent).toBe('翻译一下这段话')

    const textbox = host.querySelector<HTMLElement>('.selection-prompt-input')!
    textbox.dispatchEvent(new Event('compositionstart'))
    await nextTick()
    expect(host.querySelector('.selection-default-prompt')).toBeNull()

    textbox.textContent = '解释下原因'
    textbox.dispatchEvent(new Event('compositionend'))
    await nextTick()
    expect(model.value).toBe('解释下原因')
    expect(host.querySelector('.selection-default-prompt')).toBeNull()

    textbox.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    expect(onSubmit).toHaveBeenCalledTimes(1)

    textbox.textContent = ''
    textbox.dispatchEvent(new Event('input'))
    await nextTick()
    expect(model.value).toBe('')
    expect(host.querySelector('.selection-default-prompt')?.textContent).toBe('翻译一下这段话')
  })

  function mountEditor(initial = '') {
    const model = ref(initial)
    const onRemove = vi.fn()
    const host = document.createElement('div')
    document.body.append(host)
    const app = createApp({
      setup() {
        return () => h(SelectionPromptEditor, {
          selectedText: 'Selected excerpt',
          modelValue: model.value,
          defaultPrompt: '翻译一下这段话',
          'onUpdate:modelValue': (value: string) => { model.value = value },
          onRemoveExcerpt: onRemove,
        })
      },
    })
    app.mount(host)
    disposers.push(() => app.unmount())
    return { host, model, onRemove }
  }

  function backspace(target: HTMLElement, repeat = false) {
    const event = new KeyboardEvent('keydown', { key: 'Backspace', bubbles: true, cancelable: true, repeat })
    target.dispatchEvent(event)
    return event
  }

  it('removes the excerpt with two Backspace presses at the prompt start, ignoring held-key repeats', async () => {
    const { host, onRemove } = mountEditor()
    await nextTick()
    const textbox = host.querySelector<HTMLElement>('.selection-prompt-input')!
    const range = document.createRange()
    range.selectNodeContents(textbox)
    range.collapse(true)
    window.getSelection()!.removeAllRanges()
    window.getSelection()!.addRange(range)

    // First press selects the chip instead of deleting it outright.
    expect(backspace(textbox).defaultPrevented).toBe(true)
    await nextTick()
    expect(host.querySelector('.selection-excerpt')?.classList.contains('is-armed')).toBe(true)
    expect(onRemove).not.toHaveBeenCalled()

    // A key-repeat event (holding Backspace) must not delete it.
    backspace(textbox, true)
    expect(onRemove).not.toHaveBeenCalled()

    backspace(textbox)
    expect(onRemove).toHaveBeenCalledTimes(1)
  })

  it('does not touch the excerpt when Backspace edits typed text', async () => {
    const { host, onRemove } = mountEditor()
    await nextTick()
    const textbox = host.querySelector<HTMLElement>('.selection-prompt-input')!
    textbox.textContent = '解释'
    textbox.dispatchEvent(new Event('input'))
    await nextTick()
    const range = document.createRange()
    range.selectNodeContents(textbox)
    range.collapse(false)
    window.getSelection()!.removeAllRanges()
    window.getSelection()!.addRange(range)

    expect(backspace(textbox).defaultPrevented).toBe(false)
    await nextTick()
    expect(host.querySelector('.selection-excerpt')?.classList.contains('is-armed')).toBe(false)
    expect(onRemove).not.toHaveBeenCalled()
  })

  it('removes the excerpt from its × button', async () => {
    const { host, onRemove } = mountEditor()
    await nextTick()
    host.querySelector<HTMLButtonElement>('.selection-excerpt-remove')!.click()
    expect(onRemove).toHaveBeenCalledTimes(1)
  })
})

describe('Right-side independent SelectionSideChatPanel', () => {
  function mountWorkspaceWithSideChat(options: { mobile?: boolean } = {}) {
    const feed = document.createElement('div')
    feed.textContent = 'Preparing parallel updates for these three locations.'
    const mountEl = document.createElement('div')
    document.body.append(feed, mountEl)
    const container = ref<HTMLElement | null>(feed)
    const sideRequest = ref<SelectionSideChatRequest | null>(null)
    let nonce = 0

    const app = createApp({
      setup() {
        if (options.mobile) {
          provide(mobileWorkspaceKey, true)
        } else {
          provide(SelectionSideChatOpenKey, req => {
            sideRequest.value = { ...req, nonce: ++nonce }
          })
        }
        return () => h('div', { class: 'workspace-shell' }, [
          h(MessageSelectionSendHost, {
            container: container.value,
            graphId: 'g1',
            nodeId: 'agent-a',
          }),
          sideRequest.value
            ? h(SelectionSideChatPanel, {
              request: sideRequest.value,
              onClose: () => { sideRequest.value = null },
            })
            : null,
        ])
      },
    })
    app.mount(mountEl)
    disposers.push(() => app.unmount())
    return { feed, mountEl }
  }

  it('ignores contextmenu when no text is selected inside feed', async () => {
    const { feed } = mountWorkspaceWithSideChat()
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: true,
      rangeCount: 0,
      toString: () => '',
    } as unknown as Selection)

    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 40, clientY: 60 })
    feed.dispatchEvent(event)
    await nextTick()

    expect(event.defaultPrevented).toBe(false)
    expect(document.body.querySelector('.selection-menu')).toBeNull()
  })

  it('does not hijack long-press contextmenu in mobile workspace so native selection handles keep working', async () => {
    const { feed } = mountWorkspaceWithSideChat({ mobile: true })
    const range = document.createRange()
    range.selectNodeContents(feed.firstChild!)
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => range,
      toString: () => 'agentpark',
    } as unknown as Selection)

    const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
    feed.dispatchEvent(event)
    await nextTick()

    expect(event.defaultPrevented).toBe(false)
    expect(document.body.querySelector('.selection-menu')).toBeNull()
  })

  it('never hijacks contextmenu in Android WebView or touch-only coarse pointer devices even outside mobile workspace', async () => {
    const originalUserAgent = Object.getOwnPropertyDescriptor(window.navigator, 'userAgent')
    Object.defineProperty(window.navigator, 'userAgent', {
      configurable: true,
      value: 'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 AgentParkAndroid/0.4.14',
    })
    try {
      const { feed } = mountWorkspaceWithSideChat({ mobile: false })
      const range = document.createRange()
      range.selectNodeContents(feed.firstChild!)
      vi.spyOn(window, 'getSelection').mockReturnValue({
        isCollapsed: false,
        rangeCount: 1,
        getRangeAt: () => range,
        toString: () => 'agentpark',
      } as unknown as Selection)

      const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
      feed.dispatchEvent(event)
      await nextTick()

      expect(event.defaultPrevented).toBe(false)
      expect(document.body.querySelector('.selection-menu')).toBeNull()
    } finally {
      if (originalUserAgent) Object.defineProperty(window.navigator, 'userAgent', originalUserAgent)
      else delete (window.navigator as { userAgent?: string }).userAgent
    }
  })

  it('ignores touch-initiated contextmenu on desktop/tablet layout and still allows subsequent mouse right-click', async () => {
    const { feed } = mountWorkspaceWithSideChat()
    const range = document.createRange()
    range.selectNodeContents(feed.firstChild!)
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => range,
      toString: () => 'Preparing parallel updates',
    } as unknown as Selection)

    // Touch long-press where Android WebView cancels touch and dispatches contextmenu.
    feed.dispatchEvent(new Event('touchstart', { bubbles: true }))
    window.dispatchEvent(new Event('touchcancel', { bubbles: true }))
    const touchMenuEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
    feed.dispatchEvent(touchMenuEvent)
    await nextTick()

    expect(touchMenuEvent.defaultPrevented).toBe(false)
    expect(document.body.querySelector('.selection-menu')).toBeNull()

    // Touch PointerEvent contextmenu is also ignored.
    const pointerTouchEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
    Object.defineProperty(pointerTouchEvent, 'pointerType', { value: 'touch' })
    feed.dispatchEvent(pointerTouchEvent)
    await nextTick()

    expect(pointerTouchEvent.defaultPrevented).toBe(false)
    expect(document.body.querySelector('.selection-menu')).toBeNull()

    // Subsequent mouse pointerdown + right-click still opens the desktop selection menu.
    const mouseDown = new MouseEvent('pointerdown', { bubbles: true })
    Object.defineProperty(mouseDown, 'pointerType', { value: 'mouse' })
    feed.dispatchEvent(mouseDown)
    const mouseMenuEvent = new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 })
    feed.dispatchEvent(mouseMenuEvent)
    await nextTick()

    expect(mouseMenuEvent.defaultPrevented).toBe(true)
    expect(document.body.querySelector('.selection-menu')).not.toBeNull()
  })

  it('opens right-side independent chat, sends default translation prompt, renders reply, and supports follow-up turns', async () => {
    const { feed, mountEl } = mountWorkspaceWithSideChat()
    const range = document.createRange()
    range.selectNodeContents(feed.firstChild!)
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => range,
      toString: () => 'Preparing parallel updates',
      removeAllRanges: () => {},
      addRange: () => {},
    } as unknown as Selection)

    feed.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 80, clientY: 120 }))
    await nextTick()

    const menuItems = Array.from(document.body.querySelectorAll<HTMLButtonElement>('.selection-menu button'))
    expect(menuItems.map(item => item.textContent?.trim())).toEqual(['发送给智能体', '复制'])

    menuItems[0]!.click()
    await flushPromises()

    const sidePanel = mountEl.querySelector<HTMLElement>('.selection-side-chat')
    expect(sidePanel).not.toBeNull()
    expect(sidePanel!.querySelector('.selection-excerpt-text')?.textContent).toBe('Preparing parallel updates')
    expect(sidePanel!.querySelector('.selection-default-prompt')?.textContent).toBe('翻译一下这段话')

    // Switch target agent to agent-b (defaults to new independent session)
    const selects = Array.from(sidePanel!.querySelectorAll<HTMLSelectElement>('select'))
    expect(selects.length).toBe(2) // agent + session
    selects[0]!.value = 'agent-b'
    selects[0]!.dispatchEvent(new Event('change'))
    await flushPromises()

    // Press Enter without typing -> creates independent session and sends default translation prompt
    const textbox = sidePanel!.querySelector<HTMLElement>('.selection-prompt-input')!
    textbox.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()

    expect(createNodeSessionMock).toHaveBeenCalledWith({ graphId: 'g1', nodeId: 'agent-b' })
    expect(emitGraphMock).toHaveBeenCalledWith(
      'g1',
      'agent-b',
      '> Preparing parallel updates\n\n翻译一下这段话',
      'sess-side-1',
      expect.any(String),
    )

    // Panel stays open, binds to created session, renders messages, and switches to follow-up textarea
    expect(mountEl.querySelector('.selection-side-chat')).not.toBeNull()
    expect(readSessionHistoryMock).toHaveBeenCalled()
    expect(sidePanel!.textContent).toContain('正在准备对这三个位置进行并行更新。')

    const followUp = sidePanel!.querySelector<HTMLTextAreaElement>('.side-chat-textarea')
    expect(followUp).not.toBeNull()
    followUp!.value = '这三个位置具体是指哪些文件？'
    followUp!.dispatchEvent(new Event('input'))
    await nextTick()
    followUp!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()

    expect(emitGraphMock).toHaveBeenLastCalledWith(
      'g1',
      'agent-b',
      '这三个位置具体是指哪些文件？',
      'sess-side-1',
      expect.any(String),
    )
  })

  it('overrides default prompt when user types custom instruction in right-side chat', async () => {
    const { feed, mountEl } = mountWorkspaceWithSideChat()
    const range = document.createRange()
    range.selectNodeContents(feed.firstChild!)
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => range,
      toString: () => 'enum naming mismatches',
      removeAllRanges: () => {},
      addRange: () => {},
    } as unknown as Selection)

    feed.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 50, clientY: 50 }))
    await nextTick()
    document.body.querySelector<HTMLButtonElement>('.selection-menu button')!.click()
    await flushPromises()

    const sidePanel = mountEl.querySelector<HTMLElement>('.selection-side-chat')!
    const textbox = sidePanel.querySelector<HTMLElement>('.selection-prompt-input')!
    textbox.textContent = '帮我排查下这个枚举命名冲突'
    textbox.dispatchEvent(new Event('input'))
    await nextTick()

    expect(sidePanel.querySelector('.selection-default-prompt')).toBeNull()

    textbox.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))
    await flushPromises()

    expect(emitGraphMock).toHaveBeenCalledWith(
      'g1',
      'agent-a',
      '> enum naming mismatches\n\n帮我排查下这个枚举命名冲突',
      'sess-side-1',
      expect.any(String),
    )
  })

  it('keeps typed text as a plain follow-up after the excerpt is removed', async () => {
    const { feed, mountEl } = mountWorkspaceWithSideChat()
    const range = document.createRange()
    range.selectNodeContents(feed.firstChild!)
    vi.spyOn(window, 'getSelection').mockReturnValue({
      isCollapsed: false,
      rangeCount: 1,
      getRangeAt: () => range,
      toString: () => 'wrong selection',
      removeAllRanges: () => {},
      addRange: () => {},
    } as unknown as Selection)

    feed.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 50, clientY: 50 }))
    await nextTick()
    document.body.querySelector<HTMLButtonElement>('.selection-menu button')!.click()
    await flushPromises()

    const sidePanel = mountEl.querySelector<HTMLElement>('.selection-side-chat')!
    const textbox = sidePanel.querySelector<HTMLElement>('.selection-prompt-input')!
    textbox.textContent = '保留这句话'
    textbox.dispatchEvent(new Event('input'))
    await nextTick()

    sidePanel.querySelector<HTMLButtonElement>('.selection-excerpt-remove')!.click()
    await flushPromises()

    expect(sidePanel.querySelector('.selection-excerpt')).toBeNull()
    const followUp = sidePanel.querySelector<HTMLTextAreaElement>('.side-chat-textarea')!
    expect(followUp.value).toBe('保留这句话')
  })
})

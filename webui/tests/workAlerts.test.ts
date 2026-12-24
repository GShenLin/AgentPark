import { effectScope, nextTick, ref } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { notifyWorkAlertGraphEvent, useWorkAlerts, workAlertCopy } from '../src/composables/useWorkAlerts'
import { useNodeUnread } from '../src/composables/useNodeUnread'
import { setLocale } from '../src/i18n'
import { listNodeSessions, type SessionCompletionCursor } from '../src/nodeSessionsApi'
import { getUserInteraction } from '../src/userInteractionApi'
import { useWorkAlertPresence } from '../src/workAlertNodeWindow'
import { readCompletionPopupEnabled } from '../src/workAlertSettings'

const nativeDelivery = vi.hoisted(() => vi.fn())
const completionTone = vi.hoisted(() => vi.fn(async () => {}))
vi.mock('../src/composables/workAlertAudio', async original => ({
  ...await original<typeof import('../src/composables/workAlertAudio')>(), playCompletionTone: completionTone,
}))
vi.mock('../src/userInteractionApi', () => ({ getUserInteraction: vi.fn() }))
vi.mock('../src/nodeSessionsApi', () => ({ listNodeSessions: vi.fn() }))
vi.mock('../src/workAlertNodeWindow', async (original) => ({
  ...await original<typeof import('../src/workAlertNodeWindow')>(),
  usesNativeWorkAlerts: nativeDelivery,
}))

const state = useWorkAlerts()

function persisted(alertId: string, sessionId = 'default', completionCursor: SessionCompletionCursor | null = null) {
  return {
    event: 'work_persisted_alert', alert_id: alertId, graph_id: 'graph-a',
    node_instance_id: 'node-a', session_id: sessionId, completion_cursor: completionCursor,
  }
}

function sessionRead(sessionId: string, cursor: SessionCompletionCursor) {
  return {
    event: 'node_session_read', graph_id: 'graph-a', node_instance_id: 'node-a',
    session_id: sessionId, completion_cursor: cursor,
  }
}

function tip(id: string) {
  return {
    event: 'runtime_notice', source: 'user_interaction', stage: 'user_tip',
    graph_id: 'graph-a', node_instance_id: 'node-a', ts: '2026-09-20T12:00:00Z',
    message: JSON.stringify({ tip_id: id, title: '进度提示', message: '已完成检查，继续执行。' }),
  }
}

function interaction(requestId: string, stage = 'user_interaction_created') {
  return {
    ...tip('unused'), stage,
    message: JSON.stringify({ request_id: requestId, title: '请选择方案' }),
  }
}

beforeEach(() => {
  vi.unstubAllGlobals()
  nativeDelivery.mockReset().mockReturnValue(false)
  completionTone.mockClear()
  for (const alert of state.alerts.value) state.dismissWorkAlert(alert.id)
  const request = state.navigationRequest.value
  if (request) state.completeWorkAlertNavigation(request.nonce)
})

afterEach(() => { setLocale('en-US'); vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('Tips shared work alert channel', () => {
  it('localizes generated image alerts without exposing paths or translating arbitrary results', () => {
    const event = { ...persisted('generated-image'),
      title: 'Node work persisted', message: 'Image generation completed. [image] C:\\AgentPark\\generated_images\\logo draft.png' }
    notifyWorkAlertGraphEvent(event)
    const alert = state.latestAlert.value!
    setLocale('zh-CN')
    expect(workAlertCopy(alert)).toEqual({ title: '工作已完成', message: '图片生成完成' })
    expect(workAlertCopy({ ...alert, message: 'Image generation completed. Two variants are available.' }).message)
      .toBe('Image generation completed. Two variants are available.')
    setLocale('en-US')
    expect(workAlertCopy(alert)).toEqual({ title: 'Work completed', message: 'Image generation completed.' })
  })

  it('routes persisted work to native delivery without a second browser notification', async () => {
    nativeDelivery.mockReturnValue(true)
    const browserNotification = vi.fn()
    vi.stubGlobal('Notification', Object.assign(browserNotification, { permission: 'granted' }))
    vi.stubGlobal('window', {
      matchMedia: () => ({ matches: false }), addEventListener: vi.fn(),
      localStorage: { length: 0, setItem: vi.fn() },
    })
    notifyWorkAlertGraphEvent(persisted('native-1'))
    await vi.waitFor(() => expect(nativeDelivery).toHaveBeenCalledOnce())
    expect(browserNotification).not.toHaveBeenCalled()
    expect(state.latestAlert.value?.kind).toBe('work_persisted')
  })

  it('shows a backend launch failure and preserves the persisted-work alert', () => {
    notifyWorkAlertGraphEvent(persisted('native-failed'))
    notifyWorkAlertGraphEvent({
      event: 'node_window_alert_failed', alert_id: 'native-failed', node_instance_id: 'node-a',
      message: '节点窗口运行环境尚未安装',
    })
    expect(state.latestAlert.value?.title).toBe('智能体小窗口未能打开')
    expect(state.latestAlert.value?.message).toBe('节点窗口运行环境尚未安装')
    expect(state.alerts.value.some(alert => alert.id === 'native-failed')).toBe(true)
  })

  it('queues Tips alongside persisted-work alerts without requiring a response', () => {
    notifyWorkAlertGraphEvent(persisted('work-1'))
    notifyWorkAlertGraphEvent(tip('tip-1'))
    expect(state.alerts.value.map(alert => alert.kind)).toEqual(['work_persisted', 'tip'])
    expect(state.latestAlert.value).toEqual({
      id: 'user-tip:tip-1', kind: 'tip', graphId: 'graph-a', nodeId: 'node-a', nodeName: 'node-a',
      title: '进度提示', message: '已完成检查，继续执行。', createdAt: '2026-09-20T12:00:00Z',
    })
    state.dismissWorkAlert('user-tip:tip-1')
    expect(state.latestAlert.value?.kind).toBe('work_persisted')
  })

  it('keeps completion popups out of the visible conversation and queues work from other sessions', async () => {
    vi.stubGlobal('window', Object.assign(new EventTarget(), {
      matchMedia: () => ({ matches: false }), localStorage: { length: 0, setItem: vi.fn() },
    }))
    vi.stubGlobal('document', Object.assign(new EventTarget(), { visibilityState: 'visible', documentElement: {} }))
    const notification = vi.fn()
    vi.stubGlobal('Notification', Object.assign(notification, { permission: 'granted' }))
    const open = ref(true)
    const scope = effectScope()
    scope.run(() => useWorkAlertPresence(() => open.value ? { graphId: 'graph-a', nodeId: 'node-a', sessionId: 'default' } : null))
    try {
      const cursor = { generation: 'visible-session', sequence: 1 }
      notifyWorkAlertGraphEvent(persisted('open-session', 'default', cursor))
      notifyWorkAlertGraphEvent(persisted('background-session', 'background'))
      expect(state.alerts.value.map(alert => alert.id)).toEqual(['open-session', 'background-session'])
      expect(state.visibleAlerts.value).toHaveLength(0)
      expect(notification).not.toHaveBeenCalled()
      expect(completionTone).toHaveBeenCalledWith('open-session', undefined)
      expect(completionTone).toHaveBeenCalledWith('background-session', undefined)

      notifyWorkAlertGraphEvent(tip('during-conversation'))
      expect(state.visibleAlerts.value.map(alert => alert.id)).toEqual(['user-tip:during-conversation'])
      notifyWorkAlertGraphEvent(sessionRead('default', cursor))
      open.value = false
      await nextTick()
      expect(state.visibleAlerts.value.map(alert => alert.id)).toEqual(['background-session', 'user-tip:during-conversation'])
    } finally {
      scope.stop()
    }
  })

  it('clears a stack of read alerts without clearing later results or other sessions', () => {
    const cursor = { generation: 'read-stack', sequence: 2 }
    notifyWorkAlertGraphEvent(persisted('read-first', 'thread', { ...cursor, sequence: 1 }))
    notifyWorkAlertGraphEvent(persisted('read-second', 'thread', cursor))
    notifyWorkAlertGraphEvent(persisted('newer', 'thread', { ...cursor, sequence: 3 }))
    notifyWorkAlertGraphEvent(persisted('other-thread', 'other', { generation: 'other-thread', sequence: 1 }))
    notifyWorkAlertGraphEvent(sessionRead('thread', cursor))
    notifyWorkAlertGraphEvent(persisted('arrived-after-read', 'thread', cursor))
    expect(state.visibleAlerts.value.map(alert => alert.id)).toEqual(['newer', 'other-thread'])
  })

  it('applies group task read receipts from another window without clearing newer alerts', () => {
    const cursor = { generation: 'batch', sequence: 1 }
    notifyWorkAlertGraphEvent(persisted('batch-a', 'a', cursor))
    notifyWorkAlertGraphEvent(persisted('batch-b', 'b', cursor))
    notifyWorkAlertGraphEvent(persisted('batch-new', 'a', { ...cursor, sequence: 2 }))
    notifyWorkAlertGraphEvent({
      event: 'node_sessions_changed', graph_id: 'graph-a', node_instance_id: 'node-a',
      read_completion_cursors: { a: cursor, b: cursor },
    })
    expect(state.visibleAlerts.value.map(alert => alert.id)).toEqual(['batch-new'])
  })

  it('clears completion alerts read while the event stream was disconnected', async () => {
    const cursor = { generation: 'missed-read', sequence: 1 }
    notifyWorkAlertGraphEvent(persisted('missed-read', 'thread', cursor))
    vi.mocked(listNodeSessions).mockResolvedValueOnce({
      sessions: [{ id: 'thread', title: 'Thread', created_at: '', archived: false, title_source: null,
        processing: false, unread_completion_id: null, read_completion_cursor: cursor }],
    })
    notifyWorkAlertGraphEvent({ event: 'stream_gap' })
    await vi.waitFor(() => expect(state.visibleAlerts.value).toHaveLength(0))
  })

  it('opens the exact session of an older alert when the same node has multiple completions', () => {
    for (const suffix of ['a', 'b', 'c']) {
      notifyWorkAlertGraphEvent(persisted(`review-${suffix}`, `session-${suffix}`))
    }
    const olderAlert = state.alerts.value[0]!
    expect(state.activateWorkAlert(olderAlert)).toBe(true)
    const firstRequest = state.navigationRequest.value!
    expect(firstRequest).toMatchObject({ graphId: 'graph-a', nodeId: 'node-a', sessionId: 'session-a' })
    expect(state.alerts.value.map(alert => alert.id)).toEqual(['review-b', 'review-c'])
    state.dismissWorkAlert('review-b')
    expect(state.alerts.value.map(alert => alert.id)).toEqual(['review-c'])
    expect(state.activateWorkAlert(state.alerts.value[0]!)).toBe(true)
    state.completeWorkAlertNavigation(firstRequest.nonce)
    expect(state.navigationRequest.value?.sessionId).toBe('session-c')
  })

  it('does not offer node-only navigation for a malformed completion without a session', () => {
    for (const session_id of [undefined, ' ', 123]) {
      notifyWorkAlertGraphEvent({ ...persisted('missing-session'), session_id })
    }
    expect(state.alerts.value).toHaveLength(0)
    expect(state.navigationRequest.value).toBeNull()
  })

  it('opens the reported session from a browser notification click', () => {
    const delivered: FakeNotification[] = []
    class FakeNotification {
      static permission = 'granted'
      onclick?: () => void
      close = vi.fn()
      constructor() { delivered.push(this) }
    }
    const focus = vi.fn()
    vi.stubGlobal('Notification', FakeNotification)
    vi.stubGlobal('window', {
      matchMedia: () => ({ matches: false }), focus, addEventListener: vi.fn(),
      localStorage: { length: 0, setItem: vi.fn() },
    })
    notifyWorkAlertGraphEvent(persisted('desktop-session-click', 'background'))
    delivered[0]!.onclick!()
    expect(focus).toHaveBeenCalledOnce()
    expect(delivered[0]!.close).toHaveBeenCalledOnce()
    expect(state.navigationRequest.value).toMatchObject({ graphId: 'graph-a', nodeId: 'node-a', sessionId: 'background' })
  })

  it('keeps all pending persisted work even when the ordinary alert limit is exceeded', () => {
    for (let i = 0; i < 25; i += 1) {
      notifyWorkAlertGraphEvent(persisted(`bulk-work-${i}`))
      notifyWorkAlertGraphEvent(tip(`bulk-tip-${i}`))
    }
    expect(state.alerts.value.filter(alert => alert.kind === 'work_persisted').map(alert => alert.id))
      .toEqual(Array.from({ length: 25 }, (_, i) => `bulk-work-${i}`))
    expect(state.alerts.value.filter(alert => alert.kind === 'tip').map(alert => alert.id))
      .toEqual(Array.from({ length: 20 }, (_, i) => `user-tip:bulk-tip-${i + 5}`))
  })

  it('deduplicates delivery and ignores snapshots and malformed notices', () => {
    const event = tip('tip-2')
    notifyWorkAlertGraphEvent({ ...event, stream_snapshot: true })
    notifyWorkAlertGraphEvent({ ...event, message: '{invalid JSON' })
    notifyWorkAlertGraphEvent({ ...event, message: JSON.stringify({ tip_id: 'bad', message: 'missing title' }) })
    notifyWorkAlertGraphEvent({ ...event, source: 'unrelated' })
    expect(state.alerts.value).toHaveLength(0)
    notifyWorkAlertGraphEvent(event)
    notifyWorkAlertGraphEvent(event)
    expect(state.alerts.value).toHaveLength(1)
  })

  it('preserves long text and treats HTML-like text as notification data', () => {
    const message = '<button>这只是文本</button>\n'.repeat(200)
    notifyWorkAlertGraphEvent({
      ...tip('tip-3'), message: JSON.stringify({ tip_id: 'tip-3', title: '提示', message }),
    })
    expect(state.latestAlert.value?.message).toBe(message)
  })

  it('shows pending confirmations and closes only the matching alert when the native form opens', () => {
    notifyWorkAlertGraphEvent(interaction('native-request'))
    notifyWorkAlertGraphEvent(interaction('other-request'))
    expect(state.latestAlert.value).toMatchObject({ kind: 'user_interaction', title: '需要你的确认', message: '请选择方案' })
    const delivery = { event: 'user_interaction_delivery', request_id: 'native-request' }
    notifyWorkAlertGraphEvent({ ...delivery, desktop_status: 'failed' })
    expect(state.alerts.value).toHaveLength(2)
    notifyWorkAlertGraphEvent({ ...delivery, desktop_status: 'opened' })
    expect(state.alerts.value.map(alert => alert.id)).toEqual(['user-interaction:other-request'])
  })

  it('closes the browser notification when the user submits from another window', () => {
    const close = vi.fn()
    vi.stubGlobal('Notification', class {
      static permission = 'granted'
      close = close
    })
    vi.stubGlobal('window', { matchMedia: () => ({ matches: false }) })
    notifyWorkAlertGraphEvent(interaction('submitted-request'))
    notifyWorkAlertGraphEvent({ event: 'user_interaction_submitted', request_id: 'submitted-request' })
    expect(close).toHaveBeenCalledOnce()
    expect(state.alerts.value).toHaveLength(0)
  })

  it.each(['user_interaction_cancelled', 'user_interaction_expired'])('discards late creation after %s', stage => {
    notifyWorkAlertGraphEvent(interaction(stage, stage))
    notifyWorkAlertGraphEvent(interaction(stage))
    expect(state.alerts.value).toHaveLength(0)
  })

  it('checks reminders after a stream gap and keeps requests still awaiting display', async () => {
    notifyWorkAlertGraphEvent(interaction('lost-submission'))
    notifyWorkAlertGraphEvent(interaction('still-pending'))
    vi.mocked(getUserInteraction).mockImplementation(async id => ({
      id, status: id === 'lost-submission' ? 'submitted' : 'pending',
      schema: { title: 'Question', fields: [] },
    }))
    notifyWorkAlertGraphEvent({ event: 'stream_gap' })
    await vi.waitFor(() => expect(state.alerts.value.map(alert => alert.id)).toEqual(['user-interaction:still-pending']))
  })

  it('uses the same desktop notification delivery when permission is granted', () => {
    const delivered: { title: string, options: NotificationOptions }[] = []
    class FakeNotification {
      static permission = 'granted'
      constructor(title: string, options: NotificationOptions) { delivered.push({ title, options }) }
    }
    vi.stubGlobal('Notification', FakeNotification)
    vi.stubGlobal('window', { matchMedia: () => ({ matches: false }) })
    notifyWorkAlertGraphEvent(tip('tip-4'))
    expect(delivered).toEqual([{
      title: 'node-a · graph-a', options: { body: '已完成检查，继续执行。', tag: 'user-tip:tip-4' },
    }])
  })

  it('suppresses completion toast and browser notification when disabled while keeping audio and unread tracking', async () => {
    const storage = new Map<string, string>()
    const browserNotification = vi.fn()
    vi.stubGlobal('Notification', Object.assign(browserNotification, { permission: 'granted' }))
    vi.stubGlobal('window', {
      matchMedia: () => ({ matches: false }),
      addEventListener: vi.fn(),
      localStorage: {
        get length() { return storage.size },
        key: (index: number) => [...storage.keys()][index] ?? null,
        getItem: (key: string) => storage.get(key) ?? null,
        setItem: (key: string, value: string) => storage.set(key, value),
        removeItem: (key: string) => storage.delete(key),
      },
    })
    const unread = useNodeUnread()
    const cursor = { generation: 'quiet-popups', sequence: 1 }
    notifyWorkAlertGraphEvent({
      ...persisted('quiet-1', 'thread-q', cursor),
      completion_sound_mode: 'always',
      completion_popup_enabled: false,
    })
    expect(state.alerts.value).toHaveLength(0)
    expect(state.visibleAlerts.value).toHaveLength(0)
    expect(browserNotification).not.toHaveBeenCalled()
    expect(completionTone).toHaveBeenCalledWith('quiet-1', 'always')
    expect(unread.receipt('graph-a', 'node-a')).toBe('quiet-1')

    notifyWorkAlertGraphEvent(sessionRead('thread-q', cursor))
    expect(unread.receipt('graph-a', 'node-a')).toBe('')

    const gapCursor = { generation: 'quiet-gap', sequence: 1 }
    notifyWorkAlertGraphEvent({
      ...persisted('quiet-gap-1', 'thread-gap', gapCursor),
      completion_popup_enabled: false,
    })
    expect(unread.receipt('graph-a', 'node-a')).toBe('quiet-gap-1')
    vi.mocked(listNodeSessions).mockResolvedValueOnce({
      sessions: [{ id: 'thread-gap', title: 'Thread', created_at: '', archived: false, title_source: null,
        processing: false, unread_completion_id: null, read_completion_cursor: gapCursor }],
    })
    notifyWorkAlertGraphEvent({ event: 'stream_gap' })
    await vi.waitFor(() => expect(unread.receipt('graph-a', 'node-a')).toBe(''))

    expect(readCompletionPopupEnabled(undefined)).toBe(true)
    expect(readCompletionPopupEnabled(false)).toBe(false)
    expect(() => readCompletionPopupEnabled('false')).toThrow('Invalid completion popup setting')
    expect(() => notifyWorkAlertGraphEvent({
      ...persisted('bad-popup-flag'),
      completion_popup_enabled: 'false',
    })).toThrow('Invalid completion popup setting')
  })
})

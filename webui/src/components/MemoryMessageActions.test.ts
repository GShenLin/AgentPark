// @vitest-environment happy-dom
import { createApp, createSSRApp, h, nextTick, provide, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { describe, expect, it, vi } from 'vitest'
import MemoryMessageActions from './MemoryMessageActions.vue'
import { memoryDeleteDisabled } from './memoryActionPolicy'
import { copyNodeSession } from '../nodeSessionsApi'

describe('MemoryMessageActions branch button', () => {
  it('renders an inline branch button alongside save, copy, time, and delete when enabled', async () => {
    const html = await renderToString(createSSRApp({
      render: () => h(MemoryMessageActions, {
        showSave: true,
        showCopy: true,
        showBranch: true,
        showDelete: true,
        createdAt: '2026-12-21T17:35:00Z',
      }),
    }))
    expect(html).toContain('message-branch')
    expect(html.indexOf('message-copy')).toBeLessThan(html.indexOf('message-branch'))
    expect(html.indexOf('message-branch')).toBeLessThan(html.indexOf('message-action-time'))
    expect(html.indexOf('message-action-time')).toBeLessThan(html.indexOf('danger-button'))
  })

  it('hides the branch button by default and when read-only policy disables mutations', async () => {
    const defaultHtml = await renderToString(createSSRApp({
      render: () => h(MemoryMessageActions, { showSave: true, showCopy: true, showDelete: true }),
    }))
    expect(defaultHtml).not.toContain('message-branch')

    const readOnlyHtml = await renderToString(createSSRApp({
      setup() {
        provide(memoryDeleteDisabled, ref(true))
        return () => h(MemoryMessageActions, { showBranch: true, showDelete: true })
      },
    }))
    expect(readOnlyHtml).not.toContain('message-branch')
    expect(readOnlyHtml).not.toContain('danger-button')
  })

  it('disables and emits branch click cleanly', async () => {
    const onBranch = vi.fn()
    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp({
      render: () => h(MemoryMessageActions, {
        showBranch: true,
        branchDisabled: false,
        onBranch,
      }),
    })
    app.mount(host)
    const button = host.querySelector<HTMLButtonElement>('button.message-branch')
    expect(button).toBeTruthy()
    expect(button?.disabled).toBe(false)
    button?.click()
    await nextTick()
    expect(onBranch).toHaveBeenCalledTimes(1)
    app.unmount()
    host.remove()
  })
})

describe('copyNodeSession API', () => {
  it('omits body for full copy and sends up_to_message_id when branching', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({
      id: 'branch-1',
      title: 'Test（分支）',
      created_at: '2026-12-21T17:35:00Z',
      archived: false,
      title_source: 'manual',
      processing: false,
      unread_completion_id: null,
      read_completion_cursor: null,
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }))

    try {
      await copyNodeSession({ graphId: 'default', nodeId: 'agent1' }, 'sess1')
      const firstInit = fetchSpy.mock.calls[0]?.[1]
      expect(firstInit?.method).toBe('POST')
      expect(firstInit?.body).toBeUndefined()

      await copyNodeSession({ graphId: 'default', nodeId: 'agent1' }, 'sess1', 'msg-42')
      const secondInit = fetchSpy.mock.calls[1]?.[1]
      expect(secondInit?.method).toBe('POST')
      expect(JSON.parse(String(secondInit?.body))).toEqual({ up_to_message_id: 'msg-42' })
    } finally {
      fetchSpy.mockRestore()
    }
  })
})

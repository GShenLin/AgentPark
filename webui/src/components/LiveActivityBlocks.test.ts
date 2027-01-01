// @vitest-environment happy-dom
import { createApp, h, nextTick } from 'vue'
import { afterEach, describe, expect, it, vi } from 'vitest'
import LiveActivityBlocks from './LiveActivityBlocks.vue'

describe('LiveActivityBlocks tool stop reason input', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders a reason input to the left of the stop button and sends trimmed reason on click', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ ok: true, state: 'working', call_id: 'call-1' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp({
      render: () => h(LiveActivityBlocks, {
        nodeId: 'agent-1',
        graphId: 'default',
        blocks: [{
          id: 'b-1',
          type: 'tool_call',
          label: 'run_command',
          status: 'running',
          call_id: 'call-1',
          arguments: { CommandLine: 'sleep 10' },
        }],
      }),
    })
    app.mount(host)

    const input = host.querySelector<HTMLInputElement>('input.live-activity-stop-reason')
    const button = host.querySelector<HTMLButtonElement>('button.danger-button')
    expect(input).toBeTruthy()
    expect(button).toBeTruthy()
    // Input appears before Stop button in DOM order (to its left)
    expect(Boolean(input!.compareDocumentPosition(button!) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true)

    input!.value = '  不要关闭编辑器  '
    input!.dispatchEvent(new Event('input', { bubbles: true }))
    await nextTick()

    button!.click()
    await nextTick()
    await Promise.resolve()

    expect(fetchSpy).toHaveBeenCalledTimes(1)
    const body = JSON.parse(String(fetchSpy.mock.calls[0]?.[1]?.body))
    expect(body).toEqual({
      action: 'stop_tool_call',
      call_id: 'call-1',
      reason: '不要关闭编辑器',
    })

    app.unmount()
    host.remove()
  })

  it('submits on Enter unless IME composing, and omits reason when empty', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ ok: true, state: 'working', call_id: 'call-2' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )

    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp({
      render: () => h(LiveActivityBlocks, {
        nodeId: 'agent-1',
        graphId: 'default',
        blocks: [{
          id: 'b-2',
          type: 'tool_call',
          label: 'run_command',
          status: 'in_progress',
          call_id: 'call-2',
        }],
      }),
    })
    app.mount(host)

    const input = host.querySelector<HTMLInputElement>('input.live-activity-stop-reason')!
    // IME composition Enter must NOT trigger stop
    const composingEnter = new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true })
    input.dispatchEvent(composingEnter)
    await nextTick()
    expect(fetchSpy).not.toHaveBeenCalled()

    // Normal Enter with empty input sends stop_tool_call without reason field
    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }))
    await nextTick()
    await Promise.resolve()

    expect(fetchSpy).toHaveBeenCalledTimes(1)
    const body = JSON.parse(String(fetchSpy.mock.calls[0]?.[1]?.body))
    expect(body).toEqual({
      action: 'stop_tool_call',
      call_id: 'call-2',
    })

    app.unmount()
    host.remove()
  })
})

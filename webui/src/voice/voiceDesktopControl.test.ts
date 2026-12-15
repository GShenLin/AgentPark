import { describe, expect, it, vi } from 'vitest'
import { parseVoiceTool } from './voiceTools'
import { voiceProtocol } from './voiceProtocol'
import { runVoiceTask } from './voiceTaskRunner'

vi.mock('../voiceApi', () => ({ voiceRequest: vi.fn().mockResolvedValue({ delivery: 'accepted' }) }))

const target = { base: 'https://execution', node: 'GPT1', graph: 'default' }

describe('voice desktop control tools', () => {
  it('parses operate_desktop, steer_desktop_operation, and stop_desktop_operation strictly', () => {
    expect(parseVoiceTool('operate_desktop', 'c1', '{"goal":"Open notepad","window_hint":"Notepad"}')).toEqual({
      kind: 'desktop-operate', id: 'c1', goal: 'Open notepad', window_hint: 'Notepad',
    })
    expect(parseVoiceTool('steer_desktop_operation', 'c2', '{"instruction":"Click cancel instead"}')).toEqual({
      kind: 'desktop-steer', id: 'c2', instruction: 'Click cancel instead',
    })
    expect(parseVoiceTool('stop_desktop_operation', 'c3', '{}')).toEqual({
      kind: 'desktop-stop', id: 'c3',
    })
    expect(parseVoiceTool('operate_desktop', 'c4', '{"goal":""}')).toMatchObject({ kind: 'tool-error' })
    expect(parseVoiceTool('stop_desktop_operation', 'c5', '{"extra":1}')).toMatchObject({ kind: 'tool-error' })
  })

  it('dispatches steer and stop immediately and reports operate completion via data channel', async () => {
    const sent: object[] = []
    const protocol = voiceProtocol('openai-realtime-v4', event => sent.push(event))
    if (protocol.resultDelivery !== 'data-channel') throw new Error('expected data-channel')
    // Register call IDs as if Realtime sent function_call_arguments.done
    protocol.parse(JSON.stringify({ type: 'response.function_call_arguments.done', call_id: 'op1', name: 'operate_desktop', arguments: '{"goal":"Run build","window_hint":""}' }))
    protocol.parse(JSON.stringify({ type: 'response.function_call_arguments.done', call_id: 'st1', name: 'steer_desktop_operation', arguments: '{"instruction":"Cancel"}' }))
    protocol.parse(JSON.stringify({ type: 'response.function_call_arguments.done', call_id: 'sp1', name: 'stop_desktop_operation', arguments: '{}' }))
    protocol.dialogue.transportAvailable(true)

    const desktopControl = {
      operate: vi.fn().mockResolvedValue(JSON.stringify({ ok: true, accepted: true, operation_id: 'desk_1', status: 'running' })),
      steer: vi.fn().mockResolvedValue(JSON.stringify({ ok: true, steered: true })),
      stop: vi.fn().mockResolvedValue(JSON.stringify({ ok: true, stopped: true })),
      pollStatus: vi.fn().mockResolvedValue({
        watching: false, pushed_frames: 0,
        operation: { operation_id: 'desk_1', goal: 'Run build', status: 'completed', summary: 'Build finished', steps_executed: 3, llm_turns: 2, trace: [] },
      }),
    }

    const statuses: string[] = []
    await runVoiceTask({
      target, session: 's1', protocol, signal: new AbortController().signal,
      event: { kind: 'desktop-steer', id: 'st1', instruction: 'Cancel' },
      desktopControl, status: s => statuses.push(s), feedback: vi.fn(),
    })
    await runVoiceTask({
      target, session: 's1', protocol, signal: new AbortController().signal,
      event: { kind: 'desktop-stop', id: 'sp1' },
      desktopControl, status: s => statuses.push(s), feedback: vi.fn(),
    })
    await runVoiceTask({
      target, session: 's1', protocol, signal: new AbortController().signal,
      event: { kind: 'desktop-operate', id: 'op1', goal: 'Run build', window_hint: '' },
      desktopControl, status: s => statuses.push(s), feedback: vi.fn(),
    })

    expect(desktopControl.steer).toHaveBeenCalledWith('Cancel')
    expect(desktopControl.stop).toHaveBeenCalledOnce()
    expect(desktopControl.operate).toHaveBeenCalledWith('Run build', '')
    expect(statuses.some(s => s.includes('Build finished'))).toBe(true)
  })
})

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { deleteMobileNodeMessage, deleteMobileNodeMessages, deleteMobileNodeTurn, requestApiJson, sendMobileNodeMessage } from '../src/api'
import { resumeBoardRequests, suspendBoardRequests } from '../src/portal/boardRequests'
import { deleteSessionHistory } from '../src/nodeSessionsApi'

const fetchMock = vi.fn()
beforeEach(() => {
  resumeBoardRequests()
  vi.stubGlobal('window', { location: { pathname: `/board/${'a'.repeat(64)}`, origin: 'https://cloud.example' } })
  vi.stubGlobal('document', { querySelector: () => ({}) })
  vi.stubGlobal('fetch', fetchMock)
  fetchMock.mockReset().mockImplementation(async () => Response.json({ ok: true, deleted: 1, undo_token: 'undo-1' }))
})
afterEach(() => { suspendBoardRequests(); vi.unstubAllGlobals() })

describe('mobile memory deletion through the shared Board API', () => {
  it('cancels an old read even if its response arrives after reconnect', async () => {
    let finish!: (response: Response) => void
    fetchMock.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    const pending = requestApiJson('', '/api/read')
    suspendBoardRequests()
    resumeBoardRequests()
    finish(Response.json({ stale: true }))
    await expect(pending).rejects.toThrow('旧连接')
  })
  it('does not replay a send interrupted by reconnect', async () => {
    let fail!: (error: Error) => void
    fetchMock.mockImplementationOnce(() => new Promise((_resolve, reject) => { fail = reject }))
    const pending = sendMobileNodeMessage('local', 'g', 'n', 'draft')
    suspendBoardRequests()
    resumeBoardRequests()
    fail(new TypeError('network failed'))
    await expect(pending).rejects.toThrow('不会自动重复提交')
    expect(fetchMock).toHaveBeenCalledOnce()
  })
  it('preserves node, graph, message IDs and undo token over the P2P-compatible endpoint', async () => {
    const result = await deleteMobileNodeMessages('local', 'graph / 1', 'agent / 1', ['m1', 'm2'])
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/nodes/instances/agent%20%2F%201/memory/messages/delete?graph_id=graph%20%2F%201',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ message_ids: ['m1', 'm2'] }) }),
    )
    expect(result.undo_token).toBe('undo-1')
  })
  it('supports a single message and a complete turn through the same desktop operations', async () => {
    await deleteMobileNodeMessage('local', 'g', 'n', 'm')
    expect(fetchMock).toHaveBeenLastCalledWith('/api/nodes/instances/n/memory/messages/m?graph_id=g', expect.objectContaining({ method: 'DELETE' }))
    await deleteMobileNodeTurn('local', 'g', 'n', 'm')
    expect(fetchMock).toHaveBeenLastCalledWith('/api/nodes/instances/n/memory/turns/delete?graph_id=g', expect.objectContaining({ body: JSON.stringify({ user_message_id: 'm' }) }))
  })
  it('rejects a different PC rather than deleting on the current device', async () => {
    await expect(deleteMobileNodeMessages('other', 'g', 'n', ['m'])).rejects.toThrow('current device')
    expect(fetchMock).not.toHaveBeenCalled()
  })
  it('scopes single-message and turn deletion to the selected session', async () => {
    for (const selection of [
      { kind: 'messages' as const, message_ids: ['user-1', 'assistant-1'] },
      { kind: 'turn' as const, user_message_id: 'user-1' },
    ]) {
      await deleteSessionHistory({ graphId: 'graph / 1', nodeId: 'node / 1' }, 'session / 1', selection)
      expect(fetchMock).toHaveBeenLastCalledWith(
        '/api/nodes/instances/node%20%2F%201/sessions/session%20%2F%201/history/delete?graph_id=graph+%2F+1',
        expect.objectContaining({ method: 'POST', body: JSON.stringify(selection) }),
      )
    }
  })
})

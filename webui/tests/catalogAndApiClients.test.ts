import { afterEach, describe, expect, it, vi } from 'vitest'
import { effectScope } from 'vue'
import { createCatalogRevisionGuard, parseCatalogChangedEvent } from '../src/eventStreamProtocol'
import { fetchMcpStatus, normalizeMcpStatusSnapshot } from '../src/api/mcpStatus'
import { listTurnCheckpoints, previewTurnCheckpoint, restoreTurnCheckpoint } from '../src/api/turnCheckpoints'
import { resumeImportedConversation } from '../src/conversationImportApi'

const listeners = new Set<(payload: Record<string, unknown>) => void>()
vi.mock('../src/composables/useAppEventStream', () => ({
  subscribeAppEvents: (listener: (payload: Record<string, unknown>) => void) => {
    listeners.add(listener)
    return () => listeners.delete(listener)
  },
}))
import { useCatalogRefresh } from '../src/composables/useCatalogChanges'

afterEach(() => {
  vi.unstubAllGlobals()
  listeners.clear()
})

describe('catalog_changed event parsing, revision guard, and coalesced refresh', () => {
  it('parses catalog_changed (topic or domain) and direct notification names with revision guards', () => {
    expect(parseCatalogChangedEvent({ event: 'catalog_changed', topic: 'model_list', revision: 4, provider_id: 'openai' }))
      .toEqual({ domain: 'model_list', revision: 4, providerId: 'openai' })
    expect(parseCatalogChangedEvent({ event: 'catalog_changed', domain: 'model_list', revision: 5, provider_id: 'openai' }))
      .toEqual({ domain: 'model_list', revision: 5, providerId: 'openai' })
    expect(parseCatalogChangedEvent({ event: 'skills/changed', version: 2 }))
      .toEqual({ domain: 'skills', revision: 2 })
    expect(parseCatalogChangedEvent({ event: 'plugins_changed', revision: 7, harness_id: 'codex' }))
      .toEqual({ domain: 'plugins', revision: 7, harnessId: 'codex' })
    expect(parseCatalogChangedEvent({ event: 'node_live', revision: 1 })).toBeNull()

    const guard = createCatalogRevisionGuard()
    expect(guard.accept({ domain: 'skills', revision: 3 })).toBe(true)
    expect(guard.accept({ domain: 'skills', revision: 3 })).toBe(false)
    expect(guard.accept({ domain: 'skills', revision: 2 })).toBe(false)
    expect(guard.accept({ domain: 'skills', revision: 4 })).toBe(true)
  })

  it('coalesces overlapping refreshes and drops stale revisions', async () => {
    let resolveFirst!: () => void
    const calls: number[] = []
    const refresh = vi.fn((event: { revision: number }) => {
      calls.push(event.revision)
      if (event.revision === 1) {
        return new Promise<void>((resolve) => { resolveFirst = resolve })
      }
      return Promise.resolve()
    })

    const scope = effectScope()
    scope.run(() => useCatalogRefresh('skills', refresh))

    for (const listener of listeners) {
      listener({ event: 'catalog_changed', domain: 'skills', revision: 1 })
      listener({ event: 'catalog_changed', domain: 'skills', revision: 2 })
      listener({ event: 'catalog_changed', domain: 'skills', revision: 3 })
      listener({ event: 'catalog_changed', domain: 'skills', revision: 2 })
    }
    expect(calls).toEqual([1])

    resolveFirst()
    await vi.waitFor(() => expect(calls).toEqual([1, 3]))
    scope.stop()
  })
})

describe('MCP status and turn checkpoint API clients', () => {
  it('normalizes both dict-shaped and array-shaped /api/mcp/status payloads', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: new Headers(),
      json: async () => ({
        servers: {
          zeta: { state: 'ready', transport: 'stdio', tool_count: 5, diagnostics: [], updated_at: '2026-12-28 10:00:00' },
          alpha: { state: 'failed', transport: 'streamable-http', tool_count: 0, diagnostics: ['connection refused'], updated_at: '2026-12-28 09:59:00' },
        },
        pool_active_sessions: 2,
        updated_at: '2026-12-28 10:00:01',
      }),
    })
    vi.stubGlobal('fetch', fetchMock)

    const snapshot = await fetchMcpStatus()
    expect(fetchMock).toHaveBeenCalledWith('/api/mcp/status', expect.any(Object))
    expect(snapshot.pool_active_sessions).toBe(2)
    expect(snapshot.servers.map(s => s.name)).toEqual(['alpha', 'zeta'])
    expect(snapshot.servers[0]?.state).toBe('failed')
    expect(snapshot.servers[0]?.diagnostics).toEqual(['connection refused'])
    expect(normalizeMcpStatusSnapshot({
      servers: [{ name: 'beta', state: 'ready', transport: 'stdio', tool_count: 3, diagnostics: [], updated_at: '' }],
      pool: { active_sessions: 4 },
      generated_at: '2026-12-28T10:05:00Z',
    })).toMatchObject({ pool_active_sessions: 4, updated_at: '2026-12-28T10:05:00Z' })
    expect(normalizeMcpStatusSnapshot({ servers: [] }).servers).toEqual([])
  })

  it('calls turn checkpoint list, preview, and restore endpoints cleanly', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce({
        ok: true, status: 200, headers: new Headers(),
        json: async () => ({ checkpoints: [{ checkpoint_id: 'cp-1', turn_id: 't-1', session_id: 'default', before_tree: 'aaa', after_tree: 'bbb', created_at: '2026-12-28T00:00:00Z' }] }),
      })
      .mockResolvedValueOnce({
        ok: true, status: 200, headers: new Headers(),
        json: async () => ({ checkpoint_id: 'cp-1', can_restore: true, changes: [{ path: 'src/a.py', change_type: 'modified' }], conflicts: [] }),
      })
      .mockResolvedValueOnce({
        ok: true, status: 200, headers: new Headers(),
        json: async () => ({ checkpoint_id: 'cp-1', restored: ['src/a.py'], deleted: [], conflicts: [], skipped: [] }),
      })
    vi.stubGlobal('fetch', fetchMock)

    const listed = await listTurnCheckpoints('node-1', { graphId: 'g1', sessionId: 'default' })
    expect(listed).toHaveLength(1)
    expect(fetchMock.mock.calls[0]?.[0]).toBe('/api/nodes/instances/node-1/checkpoints?graph_id=g1&session_id=default')

    const preview = await previewTurnCheckpoint('node-1', 'cp-1', { graphId: 'g1', paths: ['src/a.py'] })
    expect(preview.can_restore).toBe(true)
    expect(fetchMock.mock.calls[1]?.[0]).toBe('/api/nodes/instances/node-1/checkpoints/cp-1/preview?graph_id=g1&path=src%2Fa.py')

    const restored = await restoreTurnCheckpoint('node-1', 'cp-1', ['src/a.py'], { graphId: 'g1' })
    expect(restored.restored).toEqual(['src/a.py'])
    expect(fetchMock.mock.calls[2]?.[0]).toBe('/api/nodes/instances/node-1/checkpoints/cp-1/restore?graph_id=g1')
    expect(fetchMock.mock.calls[2]?.[1]).toMatchObject({ method: 'POST', body: JSON.stringify({ paths: ['src/a.py'] }) })
  })

  it('calls imported conversation compaction resume endpoint cleanly', async () => {
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      headers: new Headers(),
      json: async () => ({
        session_id: 'a'.repeat(32),
        session_dir: '/tmp/sess',
        title: 'Resumed Chat',
        import_id: 'src-1',
        provider: 'chatgpt',
        conversation_id: 'c-1',
        imported_message_count: 12,
        compacted_until_id: 'imp_12',
        summary: 'Summary',
        summary_source: 'deterministic_summary',
      }),
    })
    vi.stubGlobal('fetch', fetchMock)

    const resumed = await resumeImportedConversation('', 'g1', 'agent_1', 'src-1', { title: 'Resumed Chat' })
    expect(resumed.imported_message_count).toBe(12)
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/graphs/g1/nodes/agent_1/conversation-imports/src-1/resume',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ title: 'Resumed Chat' }) }),
    )
  })
})

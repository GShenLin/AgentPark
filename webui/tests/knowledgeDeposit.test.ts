import { describe, expect, it, vi, beforeEach } from 'vitest'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
const request = vi.hoisted(() => vi.fn())
vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  getActiveApiBase: () => 'http://localhost:8000', requestApiJson: request,
}))
import { previewDeposit, saveDeposit, selectedDepositTurns, type DepositPreview } from '../src/knowledgeDepositApi'
import { depositNodeSession } from '../src/nodeSessionsApi'
import KnowledgeLibraryForm from '../src/components/settings/KnowledgeLibraryForm.vue'
import { t } from '../src/i18n'

beforeEach(() => request.mockReset())
const preview: DepositPreview = { epoch: 'a'.repeat(32), revision: 'b'.repeat(64), marked_messages: 2,
  new_messages: 4, can_attach: true, libraries: [], turns: [
    { id: 'a', created_at: '2026-10-28T10:00:00+08:00', text: 'old unselected', complete: true, message_count: 2, new_messages: 2, entries: [] },
    { id: 'b', created_at: '2026-10-28T10:01:00+08:00', text: 'already saved', complete: true, message_count: 2, new_messages: 0, entries: ['source'] },
    { id: 'c', created_at: '2026-10-28T10:02:00+08:00', text: 'new', complete: true, message_count: 2, new_messages: 2, entries: [] },
    { id: 'd', created_at: '2026-10-28T10:03:00+08:00', text: 'working', complete: false, message_count: 1, new_messages: 1, entries: [] },
  ] }

describe('chat deposit scope and persistent receipts', () => {
  it('counts only unmarked messages in complete turns, including older unselected turns', () => {
    const turns = selectedDepositTurns(preview, 'all', [], '', '')
    expect(turns.map(turn => turn.id)).toEqual(['a', 'b', 'c'])
    expect(turns.reduce((sum, turn) => sum + turn.new_messages, 0)).toBe(4)
    expect(selectedDepositTurns(preview, 'latest', [], '', '').map(t => t.id)).toEqual(['c'])
    expect(selectedDepositTurns(preview, 'selected', ['a', 'd'], '', '').map(t => t.id)).toEqual(['a'])
  })
  it('compares instants across time zones and rejects empty ranges', () => {
    expect(selectedDepositTurns(preview, 'time', [], '2026-10-28T02:01:00Z', '2026-10-28T02:02:00Z').map(t => t.id)).toEqual(['b', 'c'])
    expect(selectedDepositTurns(preview, 'time', [], '', '')).toEqual([])
  })
  it('uses target library marks and sends the epoch and revision for stale-preview protection', async () => {
    request.mockResolvedValue(preview)
    await previewDeposit('图/a', '节点', 'library')
    expect(request.mock.calls[0]![1]).toContain('/%E5%9B%BE%2Fa/nodes/%E8%8A%82%E7%82%B9/knowledge-deposit?library_id=library')
    await saveDeposit('graph', 'node', { library_id: 'library', epoch: preview.epoch, revision: preview.revision,
      title: '原文', scope: 'selected', turn_ids: ['a'], attach: false })
    expect(JSON.parse(request.mock.calls[1]![2].body)).toMatchObject({ epoch: preview.epoch, revision: preview.revision, turn_ids: ['a'] })
  })
  it('posts the selected knowledge library ID for the specific session', async () => {
    request.mockResolvedValue({ saved_messages: 2, skipped_messages: 0 })
    await depositNodeSession({ graphId: 'work', nodeId: 'node' }, 'session', 'selected-library')
    expect(request).toHaveBeenCalledExactlyOnceWith('http://localhost:8000',
      '/api/nodes/instances/node/sessions/session/knowledge-deposit?graph_id=work',
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"library_id":"selected-library"}' })
  })
  it('creates an application source without requesting a filesystem directory', async () => {
    const html = await renderToString(createSSRApp(KnowledgeLibraryForm, { library: null, applicationOnly: true }))
    expect(html).toContain(t('knowledge.applicationHint'))
    expect(html).not.toContain('placeholder="D:\\Notes"')
    expect(html).toContain(t('settingsDetail.embeddingModel'))
  })
})

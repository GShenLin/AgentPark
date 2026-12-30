// @vitest-environment happy-dom
import { expect, it } from 'vitest'
import { h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import MemoryMessageParts from '../src/components/MemoryMessageParts.vue'
import type { MessageEnvelope } from '../src/api'

it('renders assistant group messages as conversation Markdown while keeping user messages plain text', async () => {
  const assistantMessage: MessageEnvelope = {
    id: 'group-event-1',
    role: 'assistant',
    created_at: '2026-12-30T02:20:00Z',
    parts: [{
      type: 'text',
      text: '## 协作方案\n\n- **分工**：先讨论接口\n\n```ts\nconst ok = true\n```\n\n![diagram](diagram.png)',
    }],
  }
  const userMessage: MessageEnvelope = {
    id: 'group-event-2',
    role: 'user',
    created_at: '2026-12-30T02:21:00Z',
    parts: [{ type: 'text', text: '**raw** text' }],
  }

  const assistantHtml = await renderToString(h(MemoryMessageParts, {
    message: assistantMessage,
    markdownPreview: true,
    showActions: false,
    fileContext: { graphId: 'default', nodeId: 'CodexACP' },
  }))
  expect(assistantHtml).toContain('markdown-part')
  expect(assistantHtml).toContain('<h2>协作方案</h2>')
  expect(assistantHtml).toContain('<strong>分工</strong>')
  expect(assistantHtml).toContain('markdown-code-block')
  expect(assistantHtml).toContain('language-ts')
  expect(assistantHtml).toContain('node_id=CodexACP')
  expect(assistantHtml).toContain('graph_id=default')

  const userHtml = await renderToString(h(MemoryMessageParts, {
    message: userMessage,
    markdownPreview: true,
    showActions: false,
    fileContext: null,
  }))
  expect(userHtml).not.toContain('markdown-part')
  expect(userHtml).toContain('**raw** text')
})

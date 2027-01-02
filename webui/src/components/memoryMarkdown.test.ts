import { marked } from 'marked'
import { afterEach, expect, it, vi } from 'vitest'
import { renderConversationMarkdown, renderMarkdownText } from './memoryMarkdown'

afterEach(() => vi.restoreAllMocks())

it('renders a complete tool-result JSON reply without tokenizing the payload as Markdown', () => {
  const parse = vi.spyOn(marked, 'parse')
  const result = '[line 26](./src/a.ts) build_task_1 done. '.repeat(220)
  const calls = Array.from({ length: 69 }, (_, index) => ({ index, result }))
  const body = JSON.stringify({ response: '', response_metadata: { runtime_tool_calls: calls } })
  const html = renderConversationMarkdown(body)
  expect(parse).not.toHaveBeenCalled()
  expect(html).toContain('<code class="language-json">' + body.replace(/"/g, '&quot;') + '</code>')
  expect(html).toContain('markdown-code-copy')
})

it('preserves whitespace, escapes markup and keeps array values literal', () => {
  const html = renderConversationMarkdown('  [ "<img>", "**bold**", "&" ]\n')
  expect(html).toContain('>  [ &quot;&lt;img&gt;&quot;, &quot;**bold**&quot;, &quot;&amp;&quot; ]\n</code>')
})

it('renders mixed prose, links, and non-JSON brace-delimited text as Markdown', () => {
  for (const text of ['{ **bold** }', '{"key":1}\n\n**bold**']) {
    expect(renderConversationMarkdown(text)).toContain('<strong>bold</strong>')
  }
  expect(renderConversationMarkdown('[docs](https://example.com)')).toContain('<a href="https://example.com">docs</a>')
})

it('rewrites relative HTML img and picture source paths against documentPath', () => {
  const html = renderMarkdownText(
    '<picture><source srcset="assets/dark.png" /><img src="assets/light.png" alt="Scorecard" /></picture>',
    { documentPath: 'C:/Project/AgentPark/docs/ACKNOWLEDGMENTS.md' },
  )
  expect(html).toContain('/api/files/raw?path=C%3A%2FProject%2FAgentPark%2Fdocs%2Fassets%2Fdark.png')
  expect(html).toContain('/api/files/raw?path=C%3A%2FProject%2FAgentPark%2Fdocs%2Fassets%2Flight.png')
})

import { readFileSync } from 'node:fs'
import * as Vue from 'vue'
import { createSSRApp, h } from 'vue'
import { renderToString } from '@vue/server-renderer'
import { compile, NodeTypes, parse as parseTemplate, type ElementNode, type TemplateChildNode } from '@vue/compiler-dom'
import { parse } from '@vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import type { LiveActivityBlock, MessageEnvelope } from '../src/api'
import { resolveLiveCompletionHandoff } from '../src/liveCompletionHandoff'

vi.mock('../src/components/MemoryFileDiffDialog.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/ImageLightbox.vue', () => ({ default: { render: () => null } }))
import MemoryContentView from '../src/components/MemoryContentView.vue'
import ConversationHistoryFeed from '../src/components/ConversationHistoryFeed.vue'
import type { LiveResponseState } from '../src/liveResponses'

type LiveState = {
  liveMessage: string
  thinkingMessage: string
  activityMessage: string
  activityBlocks: LiveActivityBlock[]
  responseState?: LiveResponseState
}
const empty: LiveState = { liveMessage: '', thinkingMessage: '', activityMessage: '', activityBlocks: [] }
const tool: LiveActivityBlock = {
  id: 'tool-1', type: 'tool_call', label: 'inspect_device', status: 'running',
  call_id: 'call-1', arguments: { path: 'work/file.txt' }, text: 'tool-output',
}
function user(running: boolean): MessageEnvelope {
  return {
    id: 'u1', role: 'user', parts: [{ type: 'text', text: 'question' }],
    turn_summary: { turn_id: 'u1', revision: 'v1', running, item_count: 1, tool_count: 1, has_metadata: true,
      progress_segments: [{ after_message_id: null, item_count: 1, tool_count: 1 }] },
  }
}

async function desktop(state: LiveState, messages: MessageEnvelope[], markdownPreview = true) {
  const loadTurnDetails = vi.fn()
  const html = await renderToString(createSSRApp({ render: () => h(MemoryContentView, {
    mode: 'agent', memoryText: '', messages, ...state, nodeId: 'node', graphId: 'graph',
    markdownPreview, wordWrap: true, showLineNumbers: false, agentImages: [], renderedMarkdown: '',
    graphNameInput: '', graphWorkingPathInput: '', graphLoading: false, graphMemoryClearingId: '',
    graphNodesLoadingId: '', expandedGraphId: '', graphs: [], graphNodesById: {}, graphProfiles: [],
    selectedGraphProfileId: '', interactiveSessionId: '', interactiveInputText: '',
    interactiveInputDisabled: false, interactiveSending: false, loadTurnDetails,
  }) }))
  expect(loadTurnDetails).not.toHaveBeenCalled()
  expect(html).not.toContain('progress-group-list')
  return html
}

function findLive(nodes: TemplateChildNode[]): ElementNode | undefined {
  for (const node of nodes) {
    if (node.type !== NodeTypes.ELEMENT) continue
    if (node.tag === 'ConversationHistoryFeed') return node
    const found = findLive(node.children)
    if (found) return found
  }
}

// Compile the actual mobile workspace binding, not a copied test-only template.
// This detects removal, incorrect channel wiring and running-turn suppression
// without booting unrelated connection, recorder and navigation services in SSR.
function mobileRender() {
  const source = readFileSync(new URL('../src/mobile/MobileWorkspace.vue', import.meta.url), 'utf8')
  const { descriptor } = parse(source)
  expect(descriptor.scriptSetup?.content).toContain("import ConversationHistoryFeed from '../components/ConversationHistoryFeed.vue'")
  const live = findLive(parseTemplate(descriptor.template!.content).children)
  expect(live, 'MobileWorkspace must mount Live output').toBeDefined()
  const { code } = compile(live!.loc.source, { mode: 'function', prefixIdentifiers: true })
  return new Function('Vue', code)(Vue)
}

async function mobile(state: LiveState, messages: MessageEnvelope[]) {
  return renderToString(createSSRApp({
    components: { ConversationHistoryFeed },
    setup: () => ({ ...state, messages, chatTarget: { graphId: 'graph', nodeId: 'node' }, chatPosition: {}, scrollScope: 'test',
      activeTab: 'projects', settingsOpen: false, saveMessage: vi.fn(), copyMessage: vi.fn(), deleteMobileMessages: vi.fn(), workspace: {
      conversation: { value: state.responseState || {} }, loadTurnDetails: vi.fn(),
      selectedPc: { value: { id: 'local' } },
      selectedGraph: { value: { id: 'graph' } },
      selectedNode: { value: { id: 'node' } },
    } }),
    render: mobileRender(),
  }))
}

for (const [name, render] of [['desktop', desktop], ['mobile', mobile]] as const) {
  describe(`${name} Live output`, () => {
    it.each([false, true])('renders every channel independently with running=%s', async running => {
      for (const [state, text] of [
        [{ ...empty, liveMessage: 'answer-stream' }, 'answer-stream'],
        [{ ...empty, thinkingMessage: 'thinking-stream' }, 'thinking-stream'],
        [{ ...empty, activityMessage: '**activity-stream**' }, '<strong>activity-stream</strong>'],
        [{ ...empty, activityBlocks: [tool] }, 'inspect_device'],
      ] as const) {
        const html = await render(state, [user(running)])
        expect(html).toContain(text)
        expect(html).toContain('streaming')
      }
    })

    it('renders combined streams and passes node/graph IDs to running tool controls', async () => {
      const html = await render({ liveMessage: 'answer-stream', thinkingMessage: 'thinking-stream',
        activityMessage: 'activity-stream', activityBlocks: [tool] }, [user(true)])
      for (const text of ['answer-stream', 'thinking-stream', 'activity-stream', 'tool-output', 'work/file.txt', 'Stop']) {
        expect(html).toContain(text)
      }
    })

    it('renders Live before a persisted user turn arrives', async () => {
      expect(await render({ ...empty, liveMessage: 'early-stream' }, [])).toContain('early-stream')
    })

    it('keeps the model recovery notice on the active turn after reload, ahead of any queued input', async () => {
      const block: LiveActivityBlock = {
        id: 'network_retry:current', type: 'network_retry', response_id: 'u1', status: 'in_progress', label: 'Retrying',
        details: { reason: 'model_unavailable', error: 'HTTP 503', attempt: 14, max_retries: null, retry_at_ms: 1 },
      }
      const messages: MessageEnvelope[] = [user(true), {
        id: 'u2', role: 'user', parts: [{ type: 'text', text: 'queued-input' }],
      }]
      const html = await render({ ...empty, activityBlocks: [block], responseState: {
        response_id: 'u1', response_input_message_ids: ['u1'],
      } }, messages)
      expect(html.match(/Waiting for the model to recover/g)).toHaveLength(1)
      expect(html).toContain('Retry 14 in progress')
      expect(html).toContain('HTTP 503')
      expect(html.indexOf('HTTP 503')).toBeLessThan(html.indexOf('queued-input'))
      expect(html).not.toContain('live-status')
    })

    it('does not render an empty Live panel even while a turn is running', async () => {
      const html = await render(empty, [user(true)])
      expect(html).not.toMatch(/class="(?:mobile-)?live-message"/)
      expect(html).not.toContain('streaming')
    })

    it('keeps pending output visible, then removes Live after the final message is committed', async () => {
      const state = { ...empty, liveMessage: 'completed-answer' }
      expect(resolveLiveCompletionHandoff([user(true)], state.liveMessage, 'trace-1').status).toBe('pending')
      expect(await render(state, [user(true)])).toContain('completed-answer')
      const messages: MessageEnvelope[] = [user(false), {
        id: 'a1', role: 'assistant', trace_id: 'trace-1', parts: [{ type: 'text', text: state.liveMessage }],
      }]
      expect(resolveLiveCompletionHandoff(messages, state.liveMessage, 'trace-1').status).toBe('committed')
      // Both workspace controllers clear the stream on a committed handoff.
      expect(await render(empty, messages)).not.toMatch(/class="(?:mobile-)?live-message"/)
    })

    it('places separate Live blocks under their consumed inputs, including after a snapshot reload', async () => {
      const first = user(true)
      const second: MessageEnvelope = { id: 'u2', role: 'user', parts: [{ type: 'text', text: 'new-input' }] }
      const state: LiveState = { ...empty, liveMessage: 'new-answer', thinkingMessage: 'new-thinking', responseState: {
        response_id: 'u2', response_input_message_ids: ['u2'], completed_responses: [{
          id: 'u1', input_message_ids: ['u1'], input_trace_id: 'old-trace', text: 'old-answer',
          thinking_text: 'old-thinking', activity_blocks: [], is_streaming: false,
        }],
      } }
      const html = await render(state, [first, second])
      expect(html.match(/class="live-message"/g)).toHaveLength(2)
      expect(html.indexOf('old-answer')).toBeLessThan(html.indexOf('new-input'))
      expect(html.indexOf('new-input')).toBeLessThan(html.indexOf('new-answer'))
      const sections = html.split('class="live-message"')
      expect(sections[1]).toContain('old-thinking')
      expect(sections[1]).not.toContain('new-thinking')
      expect(sections[1]).not.toContain('live-status')
      expect(sections[2]).toContain('new-thinking')
      expect(sections[2]).not.toContain('old-answer')
      expect(sections[2]).toContain('streaming')
      // Reloading or reselecting uses the same server snapshot, with no local
      // remembered split points required to reconstruct the earlier response.
      expect(await render(JSON.parse(JSON.stringify(state)), [first, second])).toBe(html)
    })

    it('keeps output with the admitted input while a later user message is still queued', async () => {
      const second: MessageEnvelope = { id: 'queued', role: 'user', parts: [{ type: 'text', text: 'queued-input' }] }
      const html = await render({ ...empty, liveMessage: 'current-answer', responseState: {
        response_id: 'u1', response_input_message_ids: ['u1'],
      } }, [user(true), second])
      expect(html.match(/class="live-message"/g)).toHaveLength(1)
      expect(html.indexOf('current-answer')).toBeLessThan(html.indexOf('queued-input'))
    })
  })
}

it('preserves desktop raw activity and live text wrapping', async () => {
  const html = await desktop({ ...empty, liveMessage: 'raw-answer', activityMessage: '**raw-activity**' }, [user(true)], false)
  expect(html).toContain('**raw-activity**')
  expect(html).not.toContain('<strong>raw-activity</strong>')
  expect(html).toMatch(/class="(?=[^"]*\blog-text\b)(?=[^"]*\bwrapped\b)[^"]*"/)
})

it('uses unified turn-rail conversation markup without legacy turn dropdowns in MemoryContentView and mobile views', async () => {
  const messages: MessageEnvelope[] = [user(false), { id: 'a1', role: 'assistant', parts: [{ type: 'text', text: 'reply' }] }]
  const html = await desktop(empty, messages)
  expect(html).toContain('data-turn-key=')
  expect(html).toContain('class="panel-body message-feed chat-appearance"')
  expect(html).not.toContain('class="turn-head"')
  expect(html).not.toContain('class="turn-message-head"')
  expect(html).not.toContain('class="feed-head"')
  for (const [rel, component] of [
    ['../src/components/MemoryContentView.vue', 'MemoryTurnNavigation'],
    ['../src/components/ConversationHistoryFeed.vue', 'MemoryTurnNavigation'],
    ['../src/mobile/MobileSessionHistory.vue', 'ConversationHistoryFeed'],
    ['../src/mobile/MobileWorkspace.vue', 'ConversationHistoryFeed'],
  ] as const) {
    const src = readFileSync(new URL(rel, import.meta.url), 'utf8')
    expect(src).toContain(`<${component}`)
  }
})

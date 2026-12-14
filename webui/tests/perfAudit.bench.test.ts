// @vitest-environment happy-dom
import { performance } from 'node:perf_hooks'
import { createApp, h, reactive, nextTick } from 'vue'
import { describe, expect, it } from 'vitest'
import MemoryMessageFeed from '../src/components/MemoryMessageFeed.vue'
import MemoryMessageParts from '../src/components/MemoryMessageParts.vue'
import { renderConversationMarkdown, renderMarkdownTextWithoutKatex } from '../src/components/memoryMarkdown'
import type { MessageEnvelope } from '../src/api'

function makeMessages(count: number): MessageEnvelope[] {
  const out: MessageEnvelope[] = []
  for (let i = 0; i < count; i += 1) {
    const isUser = i % 2 === 0
    out.push({
      id: `m-${i}`,
      role: isUser ? 'user' : 'assistant',
      created_at: '2026-12-04 12:00:00',
      parts: [
        {
          type: 'text',
          text: isUser
            ? `Prompt turn #${i}: inspect \`file_${i}.ts\` and explain.`
            : `### Response ${i}\n\nHere is a summary with **markdown**, [link](https://example.com/${i}), and code:\n\n\`\`\`ts\nexport const x${i} = ${i}\n\`\`\`\n`,
        },
      ],
    })
  }
  return out
}

describe('frontend performance audit benchmark', () => {
  it('measures markdown rendering, streaming growth, and MemoryMessageFeed mount/update costs', async () => {
    const messages = makeMessages(300)

    const sampleTexts = messages
      .filter((_, idx) => idx % 2 === 1)
      .slice(0, 100)
      .map(m => String((m.parts?.[0] as { text?: string })?.text || ''))

    const tMd0 = performance.now()
    let mdBytes = 0
    for (let pass = 0; pass < 5; pass += 1) {
      for (const txt of sampleTexts) {
        mdBytes += renderConversationMarkdown(txt).length
      }
    }
    const mdRepeatMs = performance.now() - tMd0

    const paragraphs = Array.from({ length: 60 }, (_, idx) =>
      `Paragraph ${idx}: **bold** and \`inline_${idx}\`.\n\n\`\`\`ts\nconst v${idx} = ${idx * 2}\n\`\`\``,
    )
    const tStream0 = performance.now()
    let acc = ''
    let streamBytes = 0
    for (const p of paragraphs) {
      acc += (acc ? '\n\n' : '') + p
      streamBytes += renderMarkdownTextWithoutKatex(acc).length
    }
    const mdStreamMs = performance.now() - tStream0

    const scrollEl = document.createElement('div')
    Object.defineProperty(scrollEl, 'clientHeight', { value: 600, configurable: true })
    Object.defineProperty(scrollEl, 'scrollHeight', { value: 2400, configurable: true })
    document.body.appendChild(scrollEl)

    const feedProps = reactive({
      messages,
      markdownPreview: true,
      loadTurnDetails: async () => [],
      liveMessage: 'start',
      thinkingMessage: '',
      activityMessage: '',
      activityBlocks: [] as never[],
      scrollElement: scrollEl,
    })
    const feedHost = document.createElement('div')
    scrollEl.appendChild(feedHost)
    const feedApp = createApp({ render: () => h(MemoryMessageFeed, feedProps) })

    const tMount0 = performance.now()
    feedApp.mount(feedHost)
    await nextTick()
    const feedMountMs = performance.now() - tMount0
    const initialFeedItems = feedHost.querySelectorAll('.feed-item, .turn-group').length

    const tUpdate0 = performance.now()
    for (let i = 0; i < 30; i += 1) {
      feedProps.liveMessage = `start chunk ${i} ` + 'word '.repeat(i)
      await nextTick()
    }
    const feed30LiveUpdatesMs = performance.now() - tUpdate0
    feedApp.unmount()
    scrollEl.remove()

    const partsProps = reactive({
      message: messages[1]!,
      markdownPreview: true,
      deleteTitle: 'delete-init',
    })
    const partsHost = document.createElement('div')
    const partsApp = createApp({ render: () => h(MemoryMessageParts, partsProps) })
    partsApp.mount(partsHost)
    await nextTick()
    const tParts0 = performance.now()
    for (let i = 0; i < 40; i += 1) {
      partsProps.deleteTitle = `delete-${i}`
      await nextTick()
    }
    const parts40ReRendersMs = performance.now() - tParts0
    partsApp.unmount()

    console.log(
      'PERF_FRONTEND:',
      JSON.stringify({
        mdRepeat100x5_ms: Number(mdRepeatMs.toFixed(2)),
        mdStream60Chunks_ms: Number(mdStreamMs.toFixed(2)),
        feedMount300_ms: Number(feedMountMs.toFixed(2)),
        initialFeedItems,
        feed30LiveUpdates_ms: Number(feed30LiveUpdatesMs.toFixed(2)),
        parts40ReRenders_ms: Number(parts40ReRendersMs.toFixed(2)),
        checksum: mdBytes + streamBytes,
      }),
    )
    expect(mdBytes).toBeGreaterThan(0)
  })
})

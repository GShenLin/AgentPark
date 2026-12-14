import { createSSRApp, h, type Component } from 'vue'
import { renderToString } from '@vue/server-renderer'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { MessageEnvelope } from '../src/api'
import { setLocale } from '../src/i18n'

vi.mock('../src/components/MemoryFileDiffDialog.vue', () => ({
  default: { render: () => null },
}))
vi.mock('../src/components/ImageLightbox.vue', () => ({
  default: { render: () => null },
}))

import MemoryMessageParts from '../src/components/MemoryMessageParts.vue'
import MemoryMetadataDisclosure from '../src/components/MemoryMetadataDisclosure.vue'
import MemoryResponseMetadataPart from '../src/components/MemoryResponseMetadataPart.vue'
import MobileMessageText from '../src/mobile/MobileMessageText.vue'

const persistedMessage = {
  id: 'assistant-committed',
  role: 'assistant',
  created_at: '2026-07-24T12:00:00Z',
  parts: [
    { type: 'text', text: 'Committed response' },
    {
      type: 'structured',
      data: {
        kind: 'response_metadata',
        display_placement: 'associated',
        display_created_at: '2026-07-24T12:00:01Z',
        provider_requests: [{ provider: 'test-provider' }],
      },
    },
  ],
} as unknown as MessageEnvelope

async function renderComponent(
  component: Component,
  props: Record<string, unknown> = {},
  slots?: Record<string, () => unknown>,
) {
  return renderToString(createSSRApp({
    render: () => h(component, props, slots),
  }))
}

function expectCollapsedMetadata(html: string) {
  expect(html).toContain('class="metadata-disclosure"')
  expect(html).toContain('aria-expanded="false"')
  expect(html).not.toContain('metadata-disclosure-content')
}

afterEach(() => {
  vi.unstubAllGlobals()
  setLocale('en-US')
})

describe('persisted associated metadata disclosure', () => {
  it('is collapsed after the desktop history handoff', async () => {
    const html = await renderComponent(MemoryMessageParts, {
      message: persistedMessage,
      markdownPreview: true,
    })

    expectCollapsedMetadata(html)
  })

  it('is collapsed after the mobile history handoff', async () => {
    const html = await renderComponent(MobileMessageText, {
      message: persistedMessage,
    })

    expectCollapsedMetadata(html)
  })

  it('localizes the metadata disclosure on desktop and mobile, including its loading status', async () => {
    setLocale('zh-CN')
    const props = { message: persistedMessage, markdownPreview: true }
    const desktop = await renderComponent(MemoryMessageParts, props)
    const mobile = await renderComponent(MobileMessageText, { message: persistedMessage })
    for (const html of [desktop, mobile]) {
      expectCollapsedMetadata(html)
      expect(html).toContain('元数据')
      expect(html).not.toContain('>Metadata<')
    }
    expect(await renderComponent(MemoryMetadataDisclosure, { loading: true })).toContain('正在加载…')
  })

  it.each([
    { locale: 'en-US', labels: ['Final response details', 'Full-turn usage: input 1,200 / 1 request', 'Referenced web pages (1)', 'Available tools (1)', 'Provider response payload', 'Completed'] },
    { locale: 'zh-CN', labels: ['最终回复详情', '本轮总用量：输入 1,200 / 1 次请求', '引用网页（1）', '可用工具（1）', '服务商原始响应', '已完成'] },
  ] as const)('localizes expanded metadata in $locale while preserving provider data', async ({ locale, labels }) => {
    setLocale(locale)
    vi.stubGlobal('window', { location: { origin: 'http://localhost' } })
    const html = await renderComponent(MemoryResponseMetadataPart, { data: {
      scope: 'final_assistant',
      response_metadata: { response: {
        id: 'response-42', model: 'example-model', status: 'completed',
        tools: [{ type: 'function', name: 'example_tool' }],
      } },
      provider_requests: { totals: { actual_input_tokens: 1200, completed_request_count: 1 } },
      citations: [{ url: 'https://example.com/docs', title: 'Provider source title' }],
    } })
    for (const label of labels) expect(html).toContain(label)
    for (const original of ['response-42', 'example-model', 'example_tool', 'Provider source title', 'https://example.com/docs', '&quot;completed&quot;']) {
      expect(html).toContain(original)
    }
  })

  it('keeps explicit expansion as an opt-in instead of changing disclosure state semantics', async () => {
    const collapsed = await renderComponent(
      MemoryMetadataDisclosure,
      {},
      { default: () => h('span', 'metadata-body') },
    )
    const expanded = await renderComponent(
      MemoryMetadataDisclosure,
      { defaultExpanded: true },
      { default: () => h('span', 'metadata-body') },
    )

    expectCollapsedMetadata(collapsed)
    expect(expanded).toContain('class="metadata-disclosure expanded"')
    expect(expanded).toContain('aria-expanded="true"')
    expect(expanded).toContain('metadata-body')
  })
})

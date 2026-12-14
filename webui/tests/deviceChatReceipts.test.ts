import { renderToString } from 'vue/server-renderer'
import { h } from 'vue'
import { expect, test } from 'vitest'
import DeviceChatReceipts from '../src/components/device-chat/DeviceChatReceipts.vue'
import type { ChatDelivery, ChatDirectory } from '../src/deviceChatApi'

const directory: ChatDirectory = { me: 'local', ready: true, devices: [], read_receipts_unavailable: ['peer-0'] }

function renderReceipts(...states: ChatDelivery['state'][]) {
  const deliveries = states.map((state, index) => ({ state, target: `peer-${index}`, error: null }))
  return renderToString(h(DeviceChatReceipts, { directory, deliveries }))
}

test.each([
  ['pending', '未送达'],
  ['failed', '未送达'],
  ['cancelling', '未送达'],
  ['cancelled', '未送达'],
  ['delivered', '已送达'],
  ['read', '已读'],
] as const)('shows one receipt stage for %s', async (state, label) => {
  expect(await renderReceipts(state)).toMatch(new RegExp(`>\\s*${label}\\s*</span>$`))
})

test('keeps device-specific details alongside the group receipt', async () => {
  const delivered = await renderReceipts('delivered', 'pending')
  expect(delivered).toMatch(/已送达 1\/2\s*<\/summary>/)
  expect(delivered).toContain('title="对方版本不支持已读回执"')

  const read = await renderReceipts('read', 'cancelled')
  expect(read).toMatch(/已读 1\/2\s*<\/summary>/)
  expect(read).toMatch(/title="传输已取消"[^>]*>.*?未送达\s*<\/div>/s)

  expect(await renderReceipts('pending', 'failed')).toMatch(/未送达\s*<\/summary>/)
})

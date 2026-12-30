import { expect, it } from 'vitest'
import { h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import GroupMessageStatus from '../src/groups/GroupMessageStatus.vue'
import type { GroupDelivery } from '../src/groups/groupApi'

it('displays agent display names instead of raw node ids in delivery status badges', async () => {
  const deliveries: GroupDelivery[] = [
    { event_seq: 1, node_id: 'CodexACP', state: 'delivered', attempts: 1, last_error: null },
    { event_seq: 1, node_id: 'CodexACP1', state: 'pending', attempts: 0, last_error: null, started_at: '2026-12-30T02:18:27Z' },
    { event_seq: 1, node_id: 'FallbackNode', state: 'pending', attempts: 0, last_error: null },
  ]
  const html = await renderToString(h(GroupMessageStatus, {
    deliveries,
    nodeConfigs: {
      CodexACP: { DisplayName: 'CodexACP456' },
      CodexACP1: { name: 'CodexACP123' },
    },
  }))

  expect(html).toContain('>CodexACP456</strong> · 已完成')
  expect(html).toContain('>CodexACP123</strong> · 处理中')
  expect(html).toContain('>FallbackNode</strong> · 等待处理')
  expect(html).not.toContain('>CodexACP</strong>')
  expect(html).not.toContain('>CodexACP1</strong>')
})

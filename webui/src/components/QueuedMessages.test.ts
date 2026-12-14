import { createSSRApp, h, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { MessageQueue } from '../queuedMessagesApi'
import QueuedMessages from './QueuedMessages.vue'

const mock = vi.hoisted(() => ({ useQueuedMessages: vi.fn() }))
vi.mock('../composables/useQueuedMessages', () => mock)

describe('QueuedMessages immediate skill delivery', () => {
  let queue: MessageQueue
  let busyId: ReturnType<typeof ref<string>>
  beforeEach(() => {
    queue = {
      state: 'working', can_start_session: true, capability: { mode: 'steer', description: '运行中接收消息' },
      items: [{ id: 'queued', revision: 1, delivery: 'queue', message: {
        role: 'user', parts: [{ type: 'text', text: 'Use this skill' },
          { type: 'meta', meta: { requested_skills: ['review'] } }],
      } }],
    }
    busyId = ref('')
    mock.useQueuedMessages.mockReturnValue({ queue: ref(queue), busyId, error: ref(''), act: vi.fn() })
  })

  async function render() {
    const html = await renderToString(createSSRApp({
      render: () => h(QueuedMessages, { graphId: 'graph', nodeId: 'node' }),
    }))
    const button = html.match(/<button\b[^>]*class="send-now"[^>]*>/)?.[0]
    expect(button).toBeTruthy()
    return { html, button: button! }
  }

  it('allows sending a skill selection during an active task and keeps its badge', async () => {
    const { html, button } = await render()
    expect(button).not.toContain('disabled')
    expect(html).toContain('@review')
    expect(html).toContain('立即发送')
    expect(html).not.toContain('指定技能的消息将在下一轮执行')
  })

  it('still disables sending while a queue operation is in progress', async () => {
    busyId.value = 'queued'
    expect((await render()).button).toContain('disabled')
  })

  it('still disables sending for nodes without immediate delivery support', async () => {
    queue.capability.mode = 'unsupported'
    expect((await render()).button).toContain('disabled')
  })
})

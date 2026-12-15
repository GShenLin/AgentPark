import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { createApp, h, nextTick } from 'vue'
import GroupComposer from '../src/groups/GroupComposer.vue'
import { groupApi, type GroupMember } from '../src/groups/groupApi'
import {
  buildGroupMentionOptions,
  resolveGroupMentions,
  type GroupNodeConfig,
} from '../src/groups/groupMentions'

vi.mock('../src/groups/groupApi', async original => ({
  ...await original<typeof import('../src/groups/groupApi')>(),
  groupApi: { send: vi.fn() },
}))

const members: GroupMember[] = [
  { node_id: 'Agent_1', role: '组长' },
  { node_id: 'Agent_2', role: '审查数据' },
  { node_id: 'Agent_3', role: '修复代码' },
  { node_id: 'UI', role: '' },
  { node_id: 'UI-2', role: '' },
]
const nodeConfigs: Record<string, GroupNodeConfig> = {
  Agent_1: { DisplayName: 'Leader助手' },
  Agent_2: { DisplayName: '审查助手' },
  Agent_3: { DisplayName: '编写助手' },
}

const disposers: (() => void)[] = []

beforeEach(() => {
  vi.mocked(groupApi.send).mockReset().mockResolvedValue({
    seq: 1, group_id: 'g1', kind: 'message', actor_id: null, payload: {}, created_at: '',
  })
})

afterEach(() => {
  disposers.splice(0).forEach(dispose => dispose())
  document.body.replaceChildren()
})

describe('resolveGroupMentions & buildGroupMentionOptions', () => {
  test('matches single, multiple, everyone, DisplayName, longest prefix and rejects plain text', () => {
    expect(resolveGroupMentions('@审查助手 帮我查看这次 PIE 的运行时数据', members, nodeConfigs)).toEqual({
      kind: 'members', nodeIds: ['Agent_2'],
    })
    expect(resolveGroupMentions('请@审查助手 和 ＠编写助手 一起核对', members, nodeConfigs)).toEqual({
      kind: 'members', nodeIds: ['Agent_2', 'Agent_3'],
    })
    expect(resolveGroupMentions('@UI-2 核对样式', members, nodeConfigs)).toEqual({
      kind: 'members', nodeIds: ['UI-2'],
    })
    expect(resolveGroupMentions('@everyone 停一下', members, nodeConfigs)).toEqual({ kind: 'all' })
    expect(resolveGroupMentions('@所有人 停一下', members, nodeConfigs)).toEqual({ kind: 'all' })
    expect(resolveGroupMentions('请编写助手修复', members, nodeConfigs)).toEqual({ kind: 'none' })
    expect(resolveGroupMentions('email user@UI.com or @UI2 or @click', members, nodeConfigs)).toEqual({ kind: 'none' })
  })

  test('uses canonical node_id when two members share the same DisplayName', () => {
    const colliding: Record<string, GroupNodeConfig> = {
      Agent_1: { DisplayName: '助手' },
      Agent_2: { DisplayName: '助手' },
    }
    const options = buildGroupMentionOptions(members.slice(0, 2), 'Agent_1', colliding)
    expect(options.slice(0, 2).map(o => o.token)).toEqual(['Agent_1', 'Agent_2'])
    expect(resolveGroupMentions('@助手 检查', members.slice(0, 2), colliding)).toEqual({ kind: 'none' })
    expect(resolveGroupMentions('@Agent_2 检查', members.slice(0, 2), colliding)).toEqual({
      kind: 'members', nodeIds: ['Agent_2'],
    })
  })
})

function mountComposer(props: { groupChat?: boolean } = {}) {
  const sent = vi.fn()
  const host = document.createElement('div')
  document.body.append(host)
  const app = createApp({
    render: () => h(GroupComposer, {
      graphId: 'graph-1',
      groupId: 'group-1',
      members: members.slice(0, 3),
      leaderId: 'Agent_1',
      nodeConfigs,
      groupChat: props.groupChat ?? false,
      onSent: sent,
    }),
  })
  app.mount(host)
  disposers.push(() => app.unmount())
  const textarea = host.querySelector<HTMLTextAreaElement>('textarea')!
  function setInput(value: string, caret = value.length) {
    textarea.focus()
    textarea.value = value
    textarea.setSelectionRange(caret, caret)
    textarea.dispatchEvent(new InputEvent('input', { bubbles: true }))
  }
  function key(k: string, options: KeyboardEventInit = {}) {
    const event = new KeyboardEvent('keydown', { key: k, bubbles: true, cancelable: true, ...options })
    textarea.dispatchEvent(event)
    return event
  }
  return { host, textarea, sent, setInput, key }
}

describe('GroupComposer @mention workflow', () => {
  test('typing @ opens picker, Enter confirms mention without sending, and next Enter sends only to mentioned agent', async () => {
    const ui = mountComposer()
    ui.setInput('@审')
    await nextTick()
    const options = [...document.querySelectorAll<HTMLButtonElement>('[role="option"]')]
    expect(options).toHaveLength(1)
    expect(options[0]!.textContent).toContain('@审查助手')

    expect(ui.key('Enter').defaultPrevented).toBe(true)
    await nextTick()
    expect(groupApi.send).not.toHaveBeenCalled()
    expect(ui.textarea.value).toBe('@审查助手 ')
    expect(ui.host.textContent).toContain('按 @ 定向唤醒')
    expect(ui.host.textContent).toContain('发送给 审查助手')

    ui.setInput('@审查助手 帮我查一下 PIE 数据')
    await nextTick()
    ui.key('Enter')
    await nextTick()
    expect(groupApi.send).toHaveBeenCalledOnce()
    expect(vi.mocked(groupApi.send).mock.calls[0]![2]).toMatchObject({
      text: '@审查助手 帮我查一下 PIE 数据',
      intent: 'action',
      recipient_id: 'Agent_2',
      recipient_ids: undefined,
      broadcast_reason: undefined,
    })
  })

  test('multiple @mentions send recipient_ids and override default leader', async () => {
    const ui = mountComposer()
    ui.setInput('@审查助手 和 @编写助手 一起看')
    await nextTick()
    expect(ui.host.textContent).toContain('发送给 审查助手、编写助手')
    ui.key('Enter')
    await nextTick()
    expect(vi.mocked(groupApi.send).mock.calls[0]![2]).toMatchObject({
      text: '@审查助手 和 @编写助手 一起看',
      intent: 'action',
      recipient_id: undefined,
      recipient_ids: ['Agent_2', 'Agent_3'],
      broadcast_reason: undefined,
    })
  })

  test('@everyone broadcasts to all members; plain text without @ keeps default leader', async () => {
    const ui = mountComposer()
    ui.setInput('@everyone 暂停操作')
    await nextTick()
    expect(ui.host.textContent).toContain('广播给全组')
    ui.key('Enter')
    await nextTick()
    expect(vi.mocked(groupApi.send).mock.calls[0]![2]).toMatchObject({
      text: '@everyone 暂停操作',
      intent: 'action',
      recipient_id: undefined,
      recipient_ids: undefined,
      broadcast_reason: '用户通过 @everyone 发送给全组成员',
    })

    ui.setInput('请编写助手修复')
    await nextTick()
    expect(ui.host.textContent).toContain('发送给组长 Leader助手')
    ui.key('Enter')
    await nextTick()
    expect(vi.mocked(groupApi.send).mock.calls[1]![2]).toMatchObject({
      text: '请编写助手修复',
      intent: 'action',
      recipient_id: undefined,
      recipient_ids: undefined,
      broadcast_reason: undefined,
    })
  })

  test('clicking @ 成员 button inserts @ and opens the mention picker', async () => {
    const ui = mountComposer()
    const button = [...ui.host.querySelectorAll('button')].find(btn => btn.textContent?.includes('@ 成员'))!
    button.click()
    await nextTick()
    expect(ui.textarea.value).toBe('@')
    const options = [...document.querySelectorAll<HTMLButtonElement>('[role="option"]')]
    expect(options).toHaveLength(4) // 3 members + @everyone
  })

  test('group chat supports @mention to wake only targeted participant while defaulting to all', async () => {
    const ui = mountComposer({ groupChat: true })
    ui.setInput('@编写助手 帮我看看')
    await nextTick()
    expect(ui.host.textContent).toContain('发送给 编写助手')
    ui.key('Enter')
    await nextTick()
    expect(vi.mocked(groupApi.send).mock.calls[0]![2]).toMatchObject({
      text: '@编写助手 帮我看看',
      intent: 'action',
      recipient_id: 'Agent_3',
      broadcast_reason: undefined,
    })
  })
})

import { createRenderer, nextTick, ref } from 'vue'
import { expect, it, vi } from 'vitest'
import GatewayUsagePanel from '../src/components/settings/GatewayUsagePanel.vue'
import { createSettingsPageNavigation, settingsNavigationKey } from '../src/components/settings/settingsNavigation'
import type { GatewayBillingMonth, GatewayBillingRecord } from '../src/gatewayApi'
import { setLocale, useI18n } from '../src/i18n'

const { getGatewayBilling, getGatewayTaskBilling } = vi.hoisted(() => ({ getGatewayBilling: vi.fn(), getGatewayTaskBilling: vi.fn() }))
vi.mock('../src/gatewayApi', () => ({ getGatewayBilling, getGatewayTaskBilling }))

type Element = { tag: string; text: string; props: Record<string, unknown>; children: Element[]; parent?: Element }
const element = (tag: string, text = ''): Element => ({ tag, text, props: {}, children: [] })
function remove(node: Element) {
  if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
  node.parent = undefined
}
const renderer = createRenderer<Element, Element>({
  createElement: tag => element(tag), createText: text => element('#text', text), createComment: text => element('#comment', text),
  setText: (node, text) => { node.text = text }, setElementText: (node, text) => { node.text = text; node.children = [] },
  patchProp: (node, key, _, value) => { node.props[key] = value },
  insert(node, parent, anchor) {
    remove(node)
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node)
    node.parent = parent
  },
  remove, parentNode: node => node.parent ?? null,
  nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] ?? null,
})
const walk = (node: Element): Element[] => [node, ...node.children.flatMap(walk)]
const content = (node: Element): string => node.text + node.children.map(content).join('')

it.each([false, true])('returns from a device drill-down to the filtered account comparison (compact: %s)', async compactLayout => {
  const previousLocale = useI18n().locale.value
  setLocale('zh-CN')
  const desktop = { id: 'desktop', kind: 'device', keyName: null, deviceName: '工作台' } as const
  const laptop = { id: 'laptop', kind: 'device', keyName: null, deviceName: '笔记本' } as const
  const idle = { ...laptop, id: 'idle', deviceName: '本月无用量' }
  const shared = { id: 'shared', kind: 'provider_account', keyName: null, accountProvider: 'openai', accountId: 'shared', accountAlias: 'GPT_Official' } as const
  const other = { ...shared, id: 'other', accountId: 'other', accountAlias: '另一个账号' }
  const first = '2024-02-01'
  const second = '2024-02-02'
  const totals = { totalTokens: 0, inputTokens: 0, outputTokens: 0, cachedInputTokens: 0, cacheWriteInputTokens: 0,
    reasoningOutputTokens: 0, requestCount: 0, usageRequestCount: 0, missingUsageRequestCount: 0 }
  const row = (date: string, accountId: string, providerAccountId: string, modelId: string, totalTokens: number) =>
    ({ ...totals, date, accountId, providerAccountId, modelId, totalTokens, requestCount: 1 }) satisfies GatewayBillingRecord
  const days = [first, second].map(date => ({ date, totals, accounts: {} }))
  const combined = { month: '2024-02', today: second, days, accounts: [desktop, laptop, idle], providerAccounts: [shared, other],
    records: [row(first, 'desktop', 'shared', 'gpt-day-one', 17), row(second, 'desktop', 'shared', 'gpt-device-detail', 30),
      row(second, 'laptop', 'shared', 'gpt-laptop', 15), row(second, 'desktop', 'other', 'gpt-other-account', 90)],
    unavailableDevices: [{ id: 'offline', name: '离线电脑', reason: 'offline' },
      { id: 'private', name: '待授权电脑', reason: 'permission_required' }],
  } satisfies GatewayBillingMonth
  getGatewayBilling.mockImplementation(async (_, breakdown) => breakdown === 'account_device' ? combined : {
    month: '2024-02', today: second, days, accounts: [], totals, records: [],
  })
  getGatewayTaskBilling.mockImplementation(async (day: string) => ({
    date: day,
    records: combined.records.filter(record => record.date === day).map(record => ({ ...record, taskId: `device/agent:${record.modelId}` })),
    taskTitles: { 'device/agent:gpt-device-detail': '核对设备账单和模型用量报告' },
    unavailableDevices: [],
  }))

  const root = element('root')
  const app = renderer.createApp(GatewayUsagePanel)
  const compact = ref(compactLayout)
  const exit = vi.fn()
  const navigation = createSettingsPageNavigation({
    compact, exit, busy: ref(false), hasChanges: ref(false), confirmDiscard: () => false, sectionOnly: true,
  })
  app.provide(settingsNavigationKey, { compact, detailBack: navigation.detailBack })
  const find = (predicate: (node: Element) => boolean) => walk(root).find(predicate)
  const header = () => find(node => node.tag === 'header')!
  const selectWith = (option: string) => walk(header()).find(node => node.tag === 'select' && walk(node).some(child => child.props.value === option))
  const select = (node: Element | undefined, value: string) => {
    expect(node).toBeDefined()
    ;(node!.props.onChange as (event: { target: { value: string } }) => void)({ target: { value } })
  }
  const totalsRow = () => find(node => node.tag === 'tfoot')?.children[0]?.children
    .filter(node => node.tag === 'th' || node.tag === 'td').map(content)
  function clickHeader(label: string) {
    const button = walk(header()).find(node => node.tag === 'button' && content(node).trim().startsWith(label))
    expect(button).toBeDefined()
    ;(button!.props.onClick as () => void)()
  }
  try {
    app.mount(root)
    select(selectWith('account_device'), 'account_device')
    await vi.waitFor(() => expect(selectWith('shared')).toBeDefined())
    select(selectWith('shared'), 'shared')
    await nextTick()
    expect(walk(root).filter(node => node.tag === 'table')).toHaveLength(1)
    expect(totalsRow()).toEqual(['本月合计', '47', '15', '0', '62'])
    expect(content(root)).toContain('2 台设备的账单未计入')
    expect(content(root)).toContain('待授权电脑 · 尚未向本机共享账单')
    expect(walk(header()).filter(node => node.props.type === 'date')).toHaveLength(0)
    clickHeader('日期范围')
    await nextTick()
    const dates = walk(header()).filter(node => node.props.type === 'date')
    expect(dates).toHaveLength(2)
    select(dates[0], first)
    select(dates[1], first)
    await nextTick()
    expect(totalsRow()).toEqual(['合计', '17', '0', '0', '17'])
    clickHeader('清除筛选')
    await nextTick()
    select(selectWith('shared'), 'shared')
    await nextTick()
    select(selectWith('requestCount'), 'requestCount')
    await nextTick()
    expect(totalsRow()).toEqual(['本月合计', '2', '1', '0', '3'])
    select(selectWith('totalTokens'), 'totalTokens')
    await nextTick()
    const restoredDates = walk(header()).filter(node => node.props.type === 'date')
    select(restoredDates[0], second)
    select(restoredDates[1], second)
    await nextTick()
    expect(totalsRow()).toEqual(['合计', '30', '15', '0', '45'])
    const cell = find(node => node.tag === 'button' && String(node.props['aria-label']).startsWith(`${second} · 工作台 · 30`))
    expect(cell).toBeDefined()
    ;(cell!.props.onClick as () => void)()
    await vi.waitFor(() => expect(totalsRow()?.[0]).toBe('当日合计'))
    expect(getGatewayTaskBilling).toHaveBeenCalledWith(second, 'account_device', expect.any(AbortSignal))
    const detailRows = find(node => node.tag === 'tbody')!.children.filter(node => node.tag === 'tr')
    expect(detailRows).toHaveLength(1)
    const cells = detailRows[0].children.filter(node => node.tag === 'td')
    expect(cells.slice(0, 5).map(content)).toEqual([
      second, '核对设备账单和模型用…', 'GPT_Official · openai', '工作台', 'gpt-device-detail',
    ])
    expect(cells[1].props.title).toBe('核对设备账单和模型用量报告')
    expect(walk(root).filter(node => node.tag === 'table')).toHaveLength(1)

    navigation.handleBack()
    await nextTick()
    expect(exit).not.toHaveBeenCalled()
    expect(totalsRow()).toEqual(['合计', '30', '15', '0', '45'])
    expect(walk(header()).filter(node => node.props.type === 'date').map(node => node.props.value)).toEqual([second, second])
    navigation.handleBack()
    expect(exit).toHaveBeenCalledOnce()
  } finally {
    app.unmount()
    setLocale(previousLocale)
  }
})

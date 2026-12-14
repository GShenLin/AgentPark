import { reactive, ref, toRefs } from 'vue'
import type { GatewayUsageBreakdown } from '../../gatewayApi'
import type { BillingDimension, BillingFilters, BillingMetric, BillingSort } from './billingAnalysis'
import { useSettingsDetailBack } from './settingsNavigation'

export const billingViews = {
  daily: { label: 'gateway.billingViewDaily', group: ['date', 'accountId'], sort: { field: 'date', direction: 'desc' } },
  accounts: { label: 'gateway.billingViewAccounts', group: [], sort: { field: 'date', direction: 'desc' } },
  models: { label: 'gateway.billingViewModels', group: ['modelId', 'accountId'], sort: { field: 'totalTokens', direction: 'desc' } },
  records: { label: 'gateway.billingViewRecords', group: [], sort: { field: 'date', direction: 'desc' } },
  tasks: { label: 'gateway.billingViewTasks', group: [], sort: { field: 'totalTokens', direction: 'desc' } },
} as const satisfies Record<string, { label: string; group: readonly BillingDimension[]; sort: BillingSort }>
export type BillingView = keyof typeof billingViews

interface BillingViewState {
  view: BillingView
  metric: BillingMetric
  openControls: 'dates' | 'grouping' | null
  groupBy: BillingDimension | ''
  thenGroupBy: BillingDimension | ''
  breakdown: GatewayUsageBreakdown
  month: string
}

export function useBillingViews() {
  const state = reactive<BillingViewState>({
    view: 'daily', metric: 'totalTokens', openControls: null,
    groupBy: 'date', thenGroupBy: 'accountId', breakdown: 'device', month: '',
  })
  const filters = reactive<BillingFilters>({ accountId: '', providerAccountId: '', modelId: '', from: '', to: '' })
  const taskDay = ref('')
  let previousView: { state: BillingViewState; filters: BillingFilters } | undefined

  function selectView(value: string) {
    if (!Object.prototype.hasOwnProperty.call(billingViews, value) || state.view === value) return
    const next = value as BillingView
    previousView = next === 'tasks' ? { state: { ...state }, filters: { ...filters } } : undefined
    state.view = next
    if ((next === 'accounts' && state.openControls === 'grouping') || (next === 'tasks' && state.openControls === 'dates')) {
      state.openControls = null
    }
    if (next === 'tasks') taskDay.value = taskDay.value || filters.to || filters.from
    const dimensions: readonly BillingDimension[] = billingViews[next].group
    state.groupBy = dimensions[0] ?? ''
    state.thenGroupBy = dimensions[1] ?? ''
  }

  function selectMonth(value: string) {
    if (state.month === value) return
    state.month = value
    filters.from = ''
    filters.to = ''
  }

  useSettingsDetailBack(() => {
    if (!previousView) return false
    Object.assign(state, previousView.state)
    Object.assign(filters, previousView.filters)
    previousView = undefined
    return true
  })

  return { ...toRefs(state), filters, taskDay, selectView, selectMonth }
}

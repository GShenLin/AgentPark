import type { GatewayBillingRecord, GatewayUsageTotals } from '../../gatewayApi'

export const billingMetrics = {
  totalTokens: 'gateway.usageTotal',
  inputTokens: 'gateway.usageInput',
  outputTokens: 'gateway.usageOutput',
  cachedInputTokens: 'gateway.usageCached',
  requestCount: 'gateway.usageRequests',
  missingUsageRequestCount: 'gateway.billingMissingUsage',
} as const

export const billingDimensions = {
  date: 'gateway.billingDate',
  accountId: 'gateway.billingAccount',
  providerAccountId: 'gateway.billingProviderAccount',
  modelId: 'gateway.usageModel',
  taskId: 'gateway.billingTask',
} as const

export type BillingMetric = keyof typeof billingMetrics
export type BillingDimension = keyof typeof billingDimensions
export type BillingColumn = { field: BillingDimension; label: string }
export type BillingSort = { field: BillingMetric | BillingDimension; direction: 'asc' | 'desc' }
export type BillingFilters = { accountId: string; providerAccountId: string; modelId: string; from: string; to: string }

const usageTotalFields = [
  'totalTokens', 'inputTokens', 'outputTokens', 'cachedInputTokens', 'cacheWriteInputTokens', 'reasoningOutputTokens',
  'requestCount', 'usageRequestCount', 'missingUsageRequestCount',
] as const
const billingCollator = new Intl.Collator(undefined, { numeric: true })

export function filterBillingRecords(records: GatewayBillingRecord[], filter: BillingFilters) {
  return records.filter(row => (!filter.accountId || row.accountId === filter.accountId)
    && (!filter.providerAccountId || row.providerAccountId === filter.providerAccountId)
    && (!filter.modelId || row.modelId === filter.modelId)
    && (!filter.from || row.date >= filter.from) && (!filter.to || row.date <= filter.to))
}

export function sumBillingUsage(records: readonly GatewayBillingRecord[]): GatewayUsageTotals {
  const totals: GatewayUsageTotals = {
    totalTokens: 0, inputTokens: 0, outputTokens: 0, cachedInputTokens: 0, cacheWriteInputTokens: 0,
    reasoningOutputTokens: 0, requestCount: 0, usageRequestCount: 0, missingUsageRequestCount: 0,
  }
  for (const record of records) {
    for (const field of usageTotalFields) totals[field] += record[field]
  }
  return totals
}

export function partitionBillingRecords(records: GatewayBillingRecord[], dimension: BillingDimension) {
  const groups = new Map<string, GatewayBillingRecord[]>()
  for (const row of records) {
    const value = row[dimension]
    if (value === undefined) throw new Error(`Billing record has no ${dimension} dimension`)
    const group = groups.get(value)
    if (group) group.push(row)
    else groups.set(value, [row])
  }
  return groups
}

export function compareBillingValues(left: string | number, right: string | number, direction: BillingSort['direction']) {
  const comparison = typeof left === 'number' && typeof right === 'number'
    ? left - right : billingCollator.compare(String(left), String(right))
  return direction === 'asc' ? comparison : -comparison
}

export function billingAccountComparison(records: GatewayBillingRecord[], dates: string[]) {
  const visibleDates = new Set(dates)
  const includedRecords = records.filter(record => visibleDates.has(record.date))
  const byDate = partitionBillingRecords(includedRecords, 'date')
  const byAccount = partitionBillingRecords(includedRecords, 'accountId')
  const totalsByAccount = new Map([...byAccount].map(([id, rows]) => [id, sumBillingUsage(rows)]))
  const rows = dates.map(date => {
    const recordsOnDate = byDate.get(date) ?? []
    const accounts = partitionBillingRecords(recordsOnDate, 'accountId')
    return { date, totals: sumBillingUsage(recordsOnDate), byAccount: new Map(
      [...accounts].map(([id, rows]) => [id, sumBillingUsage(rows)]),
    ) }
  })
  return { rows, totalsByAccount }
}

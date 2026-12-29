import type {
  BillingCostCoverage,
  BillingCostMetadata,
  GatewayBillingCostBucket,
  GatewayBillingCostSummary,
  GatewayBillingRecord,
  GatewayUsageTotals,
} from '../../gatewayApi'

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
export type { BillingCostCoverage }

export type BillingCostSummary = {
  estimatedCost: number | null
  currency: string
  coverage: BillingCostCoverage
  missingModels: string[]
  coveredRecordCount: number
  totalRecordCount: number
}

const usageTotalFields = [
  'totalTokens', 'inputTokens', 'outputTokens', 'cachedInputTokens', 'cacheWriteInputTokens', 'reasoningOutputTokens',
  'requestCount', 'usageRequestCount', 'missingUsageRequestCount',
] as const
const billingCollator = new Intl.Collator(undefined, { numeric: true })
const VALID_COVERAGES = new Set<BillingCostCoverage>(['complete', 'partial', 'missing_rate', 'missing_model'])

function readNumericCost(record: BillingCostMetadata): number | null {
  const raw = record.estimated_cost ?? record.estimatedCost
  if (typeof raw === 'number' && Number.isFinite(raw) && raw >= 0) return raw
  return null
}

function readCoverage(record: BillingCostMetadata): BillingCostCoverage | null {
  const raw = String(record.coverage ?? '').trim().toLowerCase()
  return VALID_COVERAGES.has(raw as BillingCostCoverage) ? raw as BillingCostCoverage : null
}

function readMissingModels(record: BillingCostMetadata): string[] {
  const raw = record.missing_models ?? record.missingModels
  if (!Array.isArray(raw)) return []
  return raw.map((item) => String(item ?? '').trim()).filter(Boolean)
}

export function hasBillingCostMetadata(records: readonly BillingCostMetadata[]): boolean {
  return records.some((record) => (
    record.estimated_cost !== undefined
    || record.estimatedCost !== undefined
    || record.coverage !== undefined
    || record.currency !== undefined
    || record.missing_models !== undefined
    || record.missingModels !== undefined
  ))
}

export function aggregateBillingCost(
  records: readonly (BillingCostMetadata & { modelId?: string })[],
  fallbackCurrency = 'USD',
): BillingCostSummary {
  const defaultCurrency = String(fallbackCurrency || 'USD').trim().toUpperCase() || 'USD'
  if (!records.length) {
    return {
      estimatedCost: 0,
      currency: defaultCurrency,
      coverage: 'complete',
      missingModels: [],
      coveredRecordCount: 0,
      totalRecordCount: 0,
    }
  }

  let currency = ''
  let costSum = 0
  let coveredRecordCount = 0
  let sawMissingModel = false
  let sawMissingRate = false
  let sawPartial = false
  const missingModels = new Set<string>()

  for (const record of records) {
    const recordCurrency = String(record.currency ?? '').trim().toUpperCase()
    if (!currency && recordCurrency) currency = recordCurrency

    const modelId = String(record.modelId ?? '').trim()
    const explicitCoverage = readCoverage(record)
    const numericCost = readNumericCost(record)
    for (const model of readMissingModels(record)) missingModels.add(model)

    if (explicitCoverage === 'missing_model' || (!modelId && numericCost === null)) {
      sawMissingModel = true
      continue
    }

    if (explicitCoverage === 'partial' && numericCost === null) {
      sawPartial = true
      continue
    }

    if (explicitCoverage === 'missing_rate' || numericCost === null) {
      sawMissingRate = true
      if (modelId) missingModels.add(modelId)
      continue
    }

    costSum += numericCost
    coveredRecordCount += 1
    if (explicitCoverage === 'partial') {
      sawPartial = true
    }
  }

  let coverage: BillingCostCoverage
  if (coveredRecordCount === 0) {
    if (sawMissingRate || missingModels.size > 0) coverage = 'missing_rate'
    else if (sawPartial) coverage = 'partial'
    else coverage = 'missing_model'
  } else if (sawPartial || sawMissingRate || sawMissingModel || missingModels.size > 0) {
    coverage = 'partial'
  } else {
    coverage = 'complete'
  }

  return {
    estimatedCost: coveredRecordCount > 0 ? Number(costSum.toFixed(6)) : null,
    currency: currency || defaultCurrency,
    coverage,
    missingModels: [...missingModels].sort((a, b) => billingCollator.compare(a, b)),
    coveredRecordCount,
    totalRecordCount: records.length,
  }
}

export function summaryFromCostBucket(bucket: GatewayBillingCostBucket | null | undefined): BillingCostSummary | null {
  if (!bucket) return null
  const coverage = readCoverage(bucket) ?? 'partial'
  return {
    estimatedCost: readNumericCost(bucket),
    currency: String(bucket.currency || 'USD').trim().toUpperCase() || 'USD',
    coverage,
    missingModels: readMissingModels(bucket),
    coveredRecordCount: readNumericCost(bucket) !== null ? 1 : 0,
    totalRecordCount: 1,
  }
}

export function resolveBillingCostSummary(
  records: readonly GatewayBillingRecord[],
  reportSummary: GatewayBillingCostSummary | null | undefined,
  filters: BillingFilters,
): BillingCostSummary | null {
  if (hasBillingCostMetadata(records)) return aggregateBillingCost(records)
  if (!reportSummary) return null
  const activeFilterCount = [
    filters.accountId,
    filters.providerAccountId,
    filters.modelId,
    filters.from || filters.to,
  ].filter(Boolean).length
  if (activeFilterCount === 0) return summaryFromCostBucket(reportSummary)
  if (activeFilterCount === 1 && filters.modelId && reportSummary.by_model?.[filters.modelId]) {
    return summaryFromCostBucket(reportSummary.by_model[filters.modelId])
  }
  if (activeFilterCount === 1 && filters.accountId && reportSummary.by_account?.[filters.accountId]) {
    return summaryFromCostBucket(reportSummary.by_account[filters.accountId])
  }
  if (activeFilterCount === 1 && filters.from && filters.from === filters.to && reportSummary.by_date?.[filters.from]) {
    return summaryFromCostBucket(reportSummary.by_date[filters.from])
  }
  return null
}

export function formatEstimatedCost(
  amount: number | null | undefined,
  currency = 'USD',
  locale?: string,
): string {
  if (amount === null || amount === undefined || !Number.isFinite(amount)) return '—'
  const normalizedCurrency = String(currency || 'USD').trim().toUpperCase() || 'USD'
  const abs = Math.abs(amount)
  const fractionDigits = abs > 0 && abs < 0.01 ? 4 : 2
  const resolvedLocale = locale || (normalizedCurrency === 'CNY' ? 'zh-CN' : 'en-US')
  try {
    return new Intl.NumberFormat(resolvedLocale, {
      style: 'currency',
      currency: normalizedCurrency,
      minimumFractionDigits: 2,
      maximumFractionDigits: fractionDigits,
    }).format(amount)
  } catch {
    const symbol = normalizedCurrency === 'CNY' ? '¥' : normalizedCurrency === 'USD' ? '$' : `${normalizedCurrency} `
    return `${symbol}${amount.toFixed(fractionDigits)}`
  }
}

export function formatBillingCostNotice(
  summary: BillingCostSummary,
  translate: (key: string, params?: Record<string, string | number>) => string,
  locale?: string,
): string {
  const modelsText = summary.missingModels.join(', ')
  if (summary.coverage === 'complete') {
    return translate('gateway.billingCostComplete', {
      cost: formatEstimatedCost(summary.estimatedCost, summary.currency, locale),
    })
  }
  if (summary.coverage === 'partial') {
    return translate('gateway.billingCostPartial', {
      cost: formatEstimatedCost(summary.estimatedCost, summary.currency, locale),
      models: modelsText || '?',
    })
  }
  if (summary.coverage === 'missing_rate') {
    return translate('gateway.billingCostMissingRate', { models: modelsText || '?' })
  }
  return translate('gateway.billingCostMissingModel')
}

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
  if (hasBillingCostMetadata(records)) {
    const cost = aggregateBillingCost(records)
    totals.estimated_cost = cost.estimatedCost
    totals.currency = cost.currency
    totals.coverage = cost.coverage
    totals.missing_models = cost.missingModels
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

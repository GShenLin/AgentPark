import { afterEach, expect, it } from 'vitest'
import type { GatewayBillingRecord } from '../src/gatewayApi'
import {
  aggregateBillingCost,
  billingAccountComparison,
  filterBillingRecords,
  formatBillingCostNotice,
  formatEstimatedCost,
  sumBillingUsage,
} from '../src/components/settings/billingAnalysis'
import { setLocale, t } from '../src/i18n'

afterEach(() => setLocale('en-US'))

function usage(
  date: string,
  accountId: string,
  modelId: string,
  totalTokens: number,
  missing = 0,
  extra: Partial<GatewayBillingRecord> = {},
): GatewayBillingRecord {
  return {
    date, accountId, modelId, totalTokens, inputTokens: totalTokens, outputTokens: 0, cachedInputTokens: 0,
    cacheWriteInputTokens: 0, reasoningOutputTokens: 0, requestCount: 1, usageRequestCount: 1 - missing,
    missingUsageRequestCount: missing,
    ...extra,
  }
}

const first = '2026-11-01'
const second = '2026-11-02'
const third = '2026-11-03'
const source = [usage(first, 'a', 'model-a', 100), usage(first, 'a', 'model-b', 80), usage(first, 'b', 'model-a', 90),
  usage(second, 'a', 'model-a', 46), usage(second, 'a', 'model-b', 0, 1), usage(third, 'a', 'model-a', 72)]

it('intersects date, model, and account filters and counts missing usage without adding tokens', () => {
  const filters = { accountId: 'a', providerAccountId: '', modelId: 'model-a', from: first, to: second }
  expect(sumBillingUsage(filterBillingRecords(source, filters))).toMatchObject({ totalTokens: 146, requestCount: 2 })
  const matched = filterBillingRecords(source, { ...filters, modelId: 'model-b' })
  expect(sumBillingUsage(matched)).toMatchObject({ totalTokens: 80, requestCount: 2, missingUsageRequestCount: 1 })
})

it('isolates a shared model account across devices for daily cells, monthly totals, and drill-down', () => {
  const records = [
    { ...usage(first, 'desktop', 'model-a', 17), providerAccountId: 'shared' },
    { ...usage(second, 'desktop', 'model-b', 30), providerAccountId: 'shared' },
    { ...usage(second, 'laptop', 'model-a', 15), providerAccountId: 'shared' },
    { ...usage(second, 'desktop', 'model-a', 60), providerAccountId: 'other' },
  ]
  const filters = { providerAccountId: 'shared', accountId: '', modelId: '', from: '', to: '' }
  const comparison = billingAccountComparison(filterBillingRecords(records, filters), [first, second])
  expect(comparison.rows[0]?.byAccount.get('desktop')?.totalTokens).toBe(17)
  expect(comparison.rows[1]?.byAccount.get('laptop')?.totalTokens).toBe(15)
  expect(comparison.totalsByAccount.get('desktop')?.totalTokens).toBe(47)
  expect(comparison.totalsByAccount.get('laptop')?.totalTokens).toBe(15)
  const drillDown = filterBillingRecords(records, { ...filters, accountId: 'desktop', from: second, to: second })
  expect(drillDown).toEqual([records[1]])
})

it('sums each model into the correct daily account cell and keeps empty dates', () => {
  const comparison = billingAccountComparison(source, [first, second, third, '2026-11-04'])
  expect(comparison.rows[0]?.byAccount.get('a')?.totalTokens).toBe(180)
  expect(comparison.rows[0]?.byAccount.get('b')?.totalTokens).toBe(90)
  expect(comparison.rows[3]?.totals.totalTokens).toBe(0)
  expect(comparison.totalsByAccount.get('a')?.totalTokens).toBe(298)
  expect(comparison.totalsByAccount.get('b')?.totalTokens).toBe(90)
  expect(billingAccountComparison(source, [first]).totalsByAccount.get('a')?.totalTokens).toBe(180)
})

it('aggregates complete and partial estimated costs without masking missing rates as zero', () => {
  const completeRows = [
    usage(first, 'a', 'gpt-5', 1000, 0, { estimated_cost: 0.125, currency: 'USD', coverage: 'complete' }),
    usage(second, 'a', 'gpt-5-mini', 2000, 0, { estimated_cost: 0.025, currency: 'USD', coverage: 'complete' }),
  ]
  const complete = aggregateBillingCost(completeRows)
  expect(complete).toMatchObject({
    estimatedCost: 0.15,
    currency: 'USD',
    coverage: 'complete',
    missingModels: [],
    coveredRecordCount: 2,
    totalRecordCount: 2,
  })
  expect(sumBillingUsage(completeRows)).toMatchObject({
    totalTokens: 3000,
    estimated_cost: 0.15,
    currency: 'USD',
    coverage: 'complete',
    missing_models: [],
  })

  const partialRows = [
    usage(first, 'a', 'gpt-5', 1000, 0, { estimated_cost: 0.5, currency: 'USD', coverage: 'complete' }),
    usage(second, 'a', 'custom-unpriced', 500, 0, { estimated_cost: null, currency: 'USD', coverage: 'missing_rate', missing_models: ['custom-unpriced'] }),
  ]
  const partial = aggregateBillingCost(partialRows)
  expect(partial).toMatchObject({
    estimatedCost: 0.5,
    currency: 'USD',
    coverage: 'partial',
    missingModels: ['custom-unpriced'],
    coveredRecordCount: 1,
    totalRecordCount: 2,
  })

  setLocale('en-US')
  expect(formatBillingCostNotice(partial, t)).toContain('partial coverage')
  expect(formatBillingCostNotice(partial, t)).toContain('custom-unpriced')
  setLocale('zh-CN')
  expect(formatBillingCostNotice(partial, t)).toContain('部分覆盖')
  expect(formatBillingCostNotice(partial, t)).toContain('custom-unpriced')
})

it('reports missing_rate and missing_model explicitly and formats USD/CNY amounts', () => {
  const missingRate = aggregateBillingCost([
    usage(first, 'a', 'unknown-model', 100, 0, { estimated_cost: null, coverage: 'missing_rate' }),
  ])
  expect(missingRate.estimatedCost).toBeNull()
  expect(missingRate.coverage).toBe('missing_rate')
  expect(missingRate.missingModels).toEqual(['unknown-model'])

  const missingModel = aggregateBillingCost([
    usage(first, 'a', '', 100, 0, { estimated_cost: null, coverage: 'missing_model' }),
  ])
  expect(missingModel.estimatedCost).toBeNull()
  expect(missingModel.coverage).toBe('missing_model')

  expect(formatEstimatedCost(1.5, 'USD', 'en-US')).toBe('$1.50')
  expect(formatEstimatedCost(0.0042, 'USD', 'en-US')).toBe('$0.0042')
  expect(formatEstimatedCost(12.34, 'CNY', 'zh-CN')).toContain('12.34')
  expect(formatEstimatedCost(null, 'USD')).toBe('—')
})

<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { GatewayBillingRecord, GatewayUsageTotals } from '../../gatewayApi'
import { t } from '../../i18n'
import { billingMetrics, compareBillingValues, formatEstimatedCost, partitionBillingRecords, sumBillingUsage,
  type BillingColumn, type BillingDimension, type BillingSort } from './billingAnalysis'

const props = defineProps<{
  records: GatewayBillingRecord[]
  totals: GatewayUsageTotals
  dimensions: BillingDimension[]
  columns: BillingColumn[]
  accountLabel: (id: string) => string
  providerAccountLabel: (id: string) => string
  taskLabel: (id: string, compact?: boolean) => string
  initialSort: BillingSort
  totalLabel: string
  showCost?: boolean
  inspectDates?: boolean
}>()
const emit = defineEmits<{ inspect: [date: string] }>()

type Row = { key: string; id: string; dimension: BillingDimension; depth: number; title: string; totals: GatewayUsageTotals; expanded: boolean }
  | { key: string; record: GatewayBillingRecord }

const number = new Intl.NumberFormat()
const sort = ref<BillingSort>(props.initialSort)
const expanded = ref(new Set<string>())

watch(() => props.dimensions, () => { expanded.value.clear() })

function sortBy(field: BillingSort['field']) {
  const direction = sort.value.field === field && sort.value.direction === 'desc' ? 'asc' : 'desc'
  sort.value = { field, direction }
}

function sortAria(field: BillingSort['field']) {
  if (sort.value.field !== field) return undefined
  return sort.value.direction === 'asc' ? 'ascending' : 'descending'
}

function toggle(key: string) {
  if (!expanded.value.delete(key)) expanded.value.add(key)
}

function label(dimension: BillingDimension, value: string, compact = false) {
  if (dimension === 'accountId') return props.accountLabel(value)
  if (dimension === 'providerAccountId') return props.providerAccountLabel(value)
  if (dimension === 'taskId') return props.taskLabel(value, compact)
  return value
}

function recordLabel(record: GatewayBillingRecord, dimension: BillingDimension, compact = false) {
  const value = record[dimension]
  if (value === undefined) throw new Error(`Billing record has no ${dimension} dimension`)
  return label(dimension, value, compact)
}

function rowsFor(records: GatewayBillingRecord[], path: string[] = []): Row[] {
  const dimension = props.dimensions[path.length]
  if (!dimension) return records.map(record => ({
    key: JSON.stringify([record.date, record.accountId, record.providerAccountId, record.modelId, record.taskId]), record,
  }))

  const groups = [...partitionBillingRecords(records, dimension)].map(([id, children]) => ({
    id, title: label(dimension, id), children, totals: sumBillingUsage(children),
  }))
  const { field, direction } = sort.value
  groups.sort((left, right) => {
    if (field in billingMetrics) {
      const metric = field as keyof typeof billingMetrics
      return compareBillingValues(left.totals[metric], right.totals[metric], direction)
    }
    return compareBillingValues(left.title, right.title, dimension === field ? direction : 'asc')
  })
  return groups.flatMap(({ id, title, totals, children }) => {
    const nextPath = [...path, id]
    const key = JSON.stringify(['group', ...nextPath])
    const opened = expanded.value.has(key)
    const row = { key, id, dimension, depth: path.length, title, totals, expanded: opened }
    return opened ? [row, ...rowsFor(children, nextPath)] : [row]
  })
}

function formatRowCost(entry: GatewayUsageTotals) {
  const amount = entry.estimated_cost ?? entry.estimatedCost
  const formatted = formatEstimatedCost(amount, entry.currency || 'USD')
  return entry.coverage === 'partial' && amount != null ? `${formatted}*` : formatted
}

const rows = computed(() => {
  const { field, direction } = sort.value
  const value = (record: GatewayBillingRecord) => {
    const entry = record[field]
    return typeof entry === 'number' ? entry : recordLabel(record, field as BillingDimension)
  }
  return rowsFor([...props.records].sort((left, right) => compareBillingValues(value(left), value(right), direction)))
})
</script>

<template>
  <div class="billing-grid-wrap" tabindex="0" role="region" :aria-label="t('gateway.billingTable')">
    <table class="billing-grid">
      <thead><tr>
        <th v-for="column in columns" :key="column.field" class="billing-dimension" :class="{ 'date-column': column.field === 'date' }"
          scope="col" :aria-sort="sortAria(column.field)">
          <button type="button" class="sort-button" @click="sortBy(column.field)">
            {{ t(column.label) }} <span v-if="sort.field === column.field" aria-hidden="true">{{ sort.direction === 'asc' ? '↑' : '↓' }}</span>
          </button>
        </th>
        <th v-for="(message, metric) in billingMetrics" :key="metric" scope="col" :aria-sort="sortAria(metric)">
          <button type="button" class="sort-button" @click="sortBy(metric)">
            {{ t(message) }} <span v-if="sort.field === metric" aria-hidden="true">{{ sort.direction === 'asc' ? '↑' : '↓' }}</span>
          </button>
        </th>
        <th v-if="showCost" scope="col">{{ t('gateway.billingEstimatedCost') }}</th>
      </tr></thead>
      <tbody>
        <tr v-if="!rows.length">
          <td :colspan="columns.length + Object.keys(billingMetrics).length + (showCost ? 1 : 0)" class="empty-grid">{{ t('gateway.billingNoRecords') }}</td>
        </tr>
        <tr v-for="row in rows" :key="row.key" :class="{ 'group-row': !('record' in row), 'date-row': 'dimension' in row && row.dimension === 'date' }">
          <template v-if="'record' in row">
            <td v-for="column in columns" :key="column.field" class="billing-dimension" :class="{ 'task-cell': column.field === 'taskId' }"
              :title="column.field === 'taskId' ? recordLabel(row.record, column.field) : undefined">{{ recordLabel(row.record, column.field, true) }}</td>
            <td v-for="(_, metric) in billingMetrics" :key="metric">{{ number.format(row.record[metric]) }}</td>
            <td v-if="showCost">{{ formatRowCost(row.record) }}</td>
          </template>
          <template v-else>
            <th :colspan="columns.length" scope="row">
              <div class="group-controls" :style="{ paddingInlineStart: `${row.depth * 16}px` }">
                <template v-if="row.dimension === 'date' && inspectDates">
                  <button type="button" class="group-toggle" :aria-expanded="row.expanded"
                    :aria-label="`${row.title} · ${t('gateway.billingGroup')}`" @click="toggle(row.key)">{{ row.expanded ? '▾' : '▸' }}</button>
                  <button type="button" class="date-task-button"
                    :aria-label="`${row.title} · ${t('gateway.billingViewTasks')}`" @click="emit('inspect', row.id)">{{ row.title }}</button>
                </template>
                <button v-else type="button" class="group-button" :aria-expanded="row.expanded"
                  :title="row.dimension === 'taskId' ? `${row.title} · ${row.id}` : undefined" @click="toggle(row.key)">
                  <span aria-hidden="true">{{ row.expanded ? '▾' : '▸' }}</span> {{ row.dimension === 'taskId' ? taskLabel(row.id, true) : row.title }}
                </button>
              </div>
            </th>
            <td v-for="(_, metric) in billingMetrics" :key="metric">{{ number.format(row.totals[metric]) }}</td>
            <td v-if="showCost">{{ formatRowCost(row.totals) }}</td>
          </template>
        </tr>
      </tbody>
      <tfoot v-if="rows.length"><tr>
        <th :colspan="columns.length" scope="row">{{ totalLabel }}</th>
        <td v-for="(_, metric) in billingMetrics" :key="metric">{{ number.format(totals[metric]) }}</td>
        <td v-if="showCost">{{ formatRowCost(totals) }}</td>
      </tr></tfoot>
    </table>
  </div>
</template>

<style scoped src="./GatewayBillingGrid.css"></style>

<script setup lang="ts">
import { computed, ref } from 'vue'
import type { GatewayBillingRecord } from '../../gatewayApi'
import { t } from '../../i18n'
import { billingAccountComparison, billingMetrics, type BillingMetric } from './billingAnalysis'

const props = defineProps<{
  records: GatewayBillingRecord[]
  dates: string[]
  accounts: { id: string; label: string }[]
  label: string
  totalLabel: string
  metric: BillingMetric
}>()
const emit = defineEmits<{ inspect: [date: string, accountId?: string] }>()
const newestFirst = ref(false)
const comparison = computed(() => billingAccountComparison(props.records, props.dates))
const dailyRows = computed(() => {
  const days = newestFirst.value ? [...comparison.value.rows].reverse() : comparison.value.rows
  return days.map(day => ({ ...day, cells: props.accounts.map(account => ({
    ...account, value: day.byAccount.get(account.id)?.[props.metric],
  })) }))
})
const number = new Intl.NumberFormat()
</script>

<template>
  <div class="billing-grid-wrap" tabindex="0" role="region" :aria-label="label">
    <table class="billing-grid pivot-grid">
      <thead><tr>
        <th scope="col" class="date-column" :aria-sort="newestFirst ? 'descending' : 'ascending'">
          <button type="button" @click="newestFirst = !newestFirst">{{ t('gateway.billingDate') }} {{ newestFirst ? '↓' : '↑' }}</button>
        </th>
        <th v-for="account in accounts" :key="account.id" scope="col">{{ account.label }}</th>
        <th scope="col">{{ t('gateway.billingDayTotal') }}</th>
      </tr></thead>
      <tbody>
        <tr v-for="day in dailyRows" :key="day.date">
          <th scope="row">{{ day.date }}</th>
          <td v-for="cell in day.cells" :key="cell.id">
            <button v-if="cell.value !== undefined" type="button"
              :aria-label="`${day.date} · ${cell.label} · ${number.format(cell.value)} ${t(billingMetrics[metric])}`"
              @click="emit('inspect', day.date, cell.id)">
              {{ number.format(cell.value) }}
            </button>
            <template v-else>0</template>
          </td>
          <td>
            <button v-if="day.totals.requestCount" type="button"
              :aria-label="`${day.date} · ${t('gateway.billingDayTotal')} · ${number.format(day.totals[metric])} ${t(billingMetrics[metric])}`"
              @click="emit('inspect', day.date)">{{ number.format(day.totals[metric]) }}</button>
            <template v-else>0</template>
          </td>
        </tr>
      </tbody>
      <tfoot><tr>
        <th scope="row">{{ totalLabel }}</th>
        <td v-for="account in accounts" :key="account.id">{{ number.format(comparison.totalsByAccount.get(account.id)?.[metric] ?? 0) }}</td>
        <td>{{ number.format(dailyRows.reduce((total, day) => total + day.totals[metric], 0)) }}</td>
      </tr></tfoot>
    </table>
  </div>
</template>

<style scoped src="./GatewayBillingGrid.css"></style>

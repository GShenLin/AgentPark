<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue'
import { getGatewayBilling, getGatewayTaskBilling, type GatewayBillingMonth, type GatewayTaskBillingDay,
  type GatewayUsageIdentity, type GatewayUsageBreakdown } from '../../gatewayApi'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import GatewayBillingComparison from './GatewayBillingComparison.vue'
import GatewayBillingGrid from './GatewayBillingGrid.vue'
import { billingDimensions, billingMetrics, filterBillingRecords,
  formatBillingCostNotice, hasBillingCostMetadata, resolveBillingCostSummary, sumBillingUsage,
  type BillingColumn, type BillingDimension, type BillingMetric } from './billingAnalysis'
import { billingViews, useBillingViews, type BillingView } from './billingViews'

const breakdowns = {
  device: { label: 'gateway.billingDevice', all: 'gateway.billingAllDevices', comparison: 'gateway.billingViewDevices' },
  provider_account: { label: 'gateway.billingProviderAccount', all: 'gateway.billingAllAccounts', comparison: 'gateway.billingViewAccounts' },
  account_device: { label: 'gateway.billingAccountDevice', all: 'gateway.billingAllDevices', comparison: 'gateway.billingViewDevices' },
  gateway_key: { label: 'gateway.billingGatewayKey', all: 'gateway.billingAllKeys', comparison: 'gateway.billingViewAccounts' },
} as const satisfies Record<GatewayUsageBreakdown, { label: string; all: string; comparison: string }>

const deviceStatusLabels = {
  offline: 'gateway.billingDeviceOffline',
  permission_required: 'gateway.billingDevicePermissionRequired',
  unavailable: 'gateway.billingDeviceUnavailable',
} as const

const { view, metric, openControls, groupBy, thenGroupBy, breakdown, month, filters, taskDay, selectView, selectMonth } = useBillingViews()
const today = ref('')
const report = ref<GatewayBillingMonth | null>(null)
const taskReport = ref<GatewayTaskBillingDay | null>(null)
const taskLoading = ref(false)
const taskError = ref('')
const loading = ref(false)
const error = ref('')
let reportRequest: AbortController | undefined
let taskRequest: AbortController | undefined

const controlsId = useId()
const accounts = computed(() => report.value?.accounts ?? [])
const providerAccounts = computed(() => report.value?.providerAccounts ?? [])
const accountDeviceMode = computed(() => breakdown.value === 'account_device')
const taskView = computed(() => view.value === 'tasks')
const selectableDevices = computed(() => {
  if (!filters.providerAccountId) return accounts.value
  const ids = new Set(report.value?.records.filter(row => row.providerAccountId === filters.providerAccountId).map(row => row.accountId))
  return accounts.value.filter(account => account.kind === 'device' || ids.has(account.id))
})
const breakdownInfo = computed(() => breakdowns[breakdown.value])
const billingColumns = computed<BillingColumn[]>(() => {
  const columns: BillingColumn[] = [{ field: 'date', label: billingDimensions.date }]
  if (accountDeviceMode.value) columns.push({ field: 'providerAccountId', label: billingDimensions.providerAccountId })
  columns.push({ field: 'accountId', label: accountDeviceMode.value ? 'gateway.billingDevice' : breakdownInfo.value.label },
    { field: 'modelId', label: billingDimensions.modelId })
  if (taskView.value) columns.splice(1, 0, { field: 'taskId', label: billingDimensions.taskId })
  return columns
})
const accountLabels = computed(() => new Map(accounts.value.map(account => [account.id, formatAccount(account, accounts.value)])))
const providerAccountLabels = computed(() => new Map(providerAccounts.value.map(account => [account.id, formatAccount(account, providerAccounts.value)])))
const accountLabel = (id: string) => accountLabels.value.get(id) ?? id
const providerAccountLabel = (id: string) => providerAccountLabels.value.get(id) ?? id
const models = computed(() => [...new Set((report.value?.records ?? []).map(row => row.modelId))].sort())
const calendar = computed(() => report.value?.days.map(day => day.date).filter(day => day <= today.value) ?? [])
const activeTaskDay = computed(() => {
  if (!taskView.value || !report.value) return ''
  const dates = calendar.value
  return dates.includes(taskDay.value) ? taskDay.value : dates[dates.length - 1] ?? ''
})
const invalidRange = computed(() => [filters.from, filters.to].some(date => date && !calendar.value.includes(date))
  || Boolean(filters.from && filters.to && filters.from > filters.to))
const visibleDates = computed(() => calendar.value.filter(day => (!filters.from || day >= filters.from) && (!filters.to || day <= filters.to)))
const filtered = computed(() => Boolean(filters.accountId || filters.providerAccountId || filters.modelId
  || (!taskView.value && (filters.from || filters.to))))
const records = computed(() => taskView.value
  ? filterBillingRecords(taskReport.value?.records ?? [], { ...filters, from: '', to: '' })
  : filterBillingRecords(report.value?.records ?? [], { ...filters, to: filters.to || today.value }))
const totals = computed(() => sumBillingUsage(records.value))
const showCost = computed(() => hasBillingCostMetadata(records.value))
const costSummary = computed(() => resolveBillingCostSummary(
  records.value,
  taskView.value ? undefined : report.value?.cost_summary,
  filters,
))
const costNotice = computed(() => costSummary.value ? formatBillingCostNotice(costSummary.value, t) : '')
const totalLabel = computed(() => t(taskView.value ? 'gateway.billingDayTotal'
  : filters.from || filters.to ? 'gateway.billingFilteredTotal' : 'gateway.billingMonthTotal'))
const unavailableDevices = computed(() => taskView.value ? taskReport.value?.unavailableDevices : report.value?.unavailableDevices)
const comparisonAccounts = computed(() => selectableDevices.value.filter(account => !filters.accountId || account.id === filters.accountId)
  .map(account => ({ id: account.id, label: accountLabel(account.id) })))
const groupDimensions = computed(() => [groupBy.value, thenGroupBy.value].filter((field): field is BillingDimension => !!field))

function formatAccount(account: GatewayUsageIdentity, candidates: GatewayUsageIdentity[]): string {
  if (account.kind === 'gateway_client') return t('gateway.billingClientAddress', { address: account.clientAddress, device: account.deviceName })
  if (account.kind === 'unknown_client') return t('gateway.billingUnknownClient', { device: account.deviceName })
  if (account.kind === 'device') {
    const duplicate = candidates.some(candidate => candidate.kind === 'device' && candidate.id !== account.id && candidate.deviceName === account.deviceName)
    return duplicate ? `${account.deviceName} (${(account.workspaceId ?? account.id).slice(0, 12)})` : account.deviceName
  }
  if (account.kind === 'provider_account') {
    const alias = account.accountAlias
    const duplicates = alias && candidates.some(candidate => candidate.kind === 'provider_account'
      && candidate.id !== account.id && candidate.accountProvider === account.accountProvider && candidate.accountAlias === alias)
    const name = alias ? `${alias}${duplicates ? ` (${account.accountId})` : ''}` : account.accountId
    return `${name} · ${account.accountProvider}`
  }
  if (account.kind === 'key') {
    if (account.id.startsWith('key-name:')) return t('gateway.billingHistoricalKey', { name: account.keyName })
    const duplicates = candidates.some(candidate => candidate.kind === 'key' && candidate.id !== account.id
      && candidate.keyName === account.keyName && !candidate.id.startsWith('key-name:'))
    return duplicates ? `${account.keyName} (${account.id.slice(4)})` : account.keyName
  }
  return t({ no_key: 'gateway.usageNoKey', legacy: 'gateway.usageLegacy', agent_node: 'gateway.usageAgentNode',
    unattributed: 'gateway.billingUnattributed' }[account.kind])
}

function selectBreakdown(value: string) {
  if (!Object.prototype.hasOwnProperty.call(breakdowns, value) || value === breakdown.value) return
  filters.accountId = ''
  filters.providerAccountId = ''
  breakdown.value = value as GatewayUsageBreakdown
  if (accountDeviceMode.value && !taskView.value) selectView('accounts')
  if (groupBy.value === 'providerAccountId') selectGroup('')
  else if (thenGroupBy.value === 'providerAccountId') thenGroupBy.value = ''
}

function viewTitle(value: BillingView) {
  return t(value === 'accounts' ? breakdownInfo.value.comparison : billingViews[value].label)
}

function selectMetric(value: string) {
  if (Object.prototype.hasOwnProperty.call(billingMetrics, value)) metric.value = value as BillingMetric
}

function toggleControls(section: 'dates' | 'grouping') {
  openControls.value = openControls.value === section ? null : section
}

function groupField(value: string): BillingDimension | '' {
  return billingColumns.value.find(column => column.field === value)?.field ?? ''
}

function selectGroup(value: string) {
  groupBy.value = groupField(value)
  if (!groupBy.value || groupBy.value === thenGroupBy.value) thenGroupBy.value = ''
}

function clearFilters() {
  Object.assign(filters, { accountId: '', providerAccountId: '', modelId: '', from: '', to: '' })
}

function inspectDay(date: string, accountId?: string) {
  selectView('tasks')
  taskDay.value = date
  if (accountId) filters.accountId = accountId
}

function inspectToday() {
  inspectDay(today.value)
  const currentMonth = today.value.slice(0, 7)
  if (report.value?.month !== currentMonth) selectMonth(currentMonth)
}

function taskLabel(id: string, compact = false) {
  const title = taskReport.value?.taskTitles[id]
  if (title) {
    if (!compact) return title
    const characters = Array.from(title)
    return characters.length > 10 ? `${characters.slice(0, 10).join('')}…` : title
  }
  const identity = accountDeviceMode.value ? id.slice(id.indexOf('/') + 1) : id
  if (identity.startsWith('agent:')) return t('gateway.billingAgentTask', { id: identity.slice(6, 18) })
  if (identity.startsWith('gateway:')) return t('gateway.billingGatewayRequest', { id: identity.slice(8, 24) })
  return t('gateway.billingUnknownTask')
}

async function loadTaskDay(day: string) {
  taskRequest?.abort()
  taskReport.value = null
  taskError.value = ''
  taskLoading.value = !!day
  if (!day) return
  const request = taskRequest = new AbortController()
  try {
    const next = await getGatewayTaskBilling(day, breakdown.value, request.signal)
    if (request.signal.aborted) return
    if (next.date !== day || !Array.isArray(next.records) || next.records.some(row => !row.taskId)) {
      throw new Error(t('gateway.billingUpdateRequired'))
    }
    taskReport.value = next
  } catch (cause) {
    if (!request.signal.aborted) taskError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    if (!request.signal.aborted) taskLoading.value = false
  }
}

async function loadReport() {
  reportRequest?.abort()
  const request = reportRequest = new AbortController()
  report.value = null
  loading.value = true
  error.value = ''
  try {
    const next = await getGatewayBilling(month.value, breakdown.value, request.signal)
    if (request.signal.aborted) return
    if (!Array.isArray(next.records) || (accountDeviceMode.value && !Array.isArray(next.providerAccounts))) {
      throw new Error(t('gateway.billingUpdateRequired'))
    }
    today.value = next.today
    report.value = next
    if (!next.providerAccounts?.some(account => account.id === filters.providerAccountId)) filters.providerAccountId = ''
    if (!selectableDevices.value.some(account => account.id === filters.accountId)) filters.accountId = ''
    if (!next.records.some(row => row.modelId === filters.modelId)) filters.modelId = ''
  } catch (cause) {
    if (!request.signal.aborted) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    if (!request.signal.aborted) loading.value = false
  }
}

watch(() => filters.providerAccountId, () => {
  if (report.value && !selectableDevices.value.some(device => device.id === filters.accountId)) filters.accountId = ''
})
watch([month, breakdown], loadReport)
watch(activeTaskDay, loadTaskDay)
onMounted(loadReport)
onBeforeUnmount(() => { reportRequest?.abort(); taskRequest?.abort() })
</script>

<template>
  <section class="billing" :aria-label="t('gateway.billingTable')" :aria-busy="loading || taskLoading">
    <header class="billing-toolbar">
      <div class="billing-controls">
        <label class="billing-field">
          <span>{{ t('gateway.billingMonth') }}</span>
          <FormTextInput :model-value="month || report?.month || today.slice(0, 7)" type="month" :max="today.slice(0, 7)"
            compact @change="selectMonth" />
        </label>
        <label class="billing-field">
          <span>{{ t('gateway.billingBreakdown') }}</span>
          <FormSelect :model-value="breakdown" compact @update:model-value="selectBreakdown">
            <option v-for="(item, id) in breakdowns" :key="id" :value="id">{{ t(item.label) }}</option>
          </FormSelect>
        </label>
        <label class="billing-field">
          <span>{{ t('gateway.billingViews') }}</span>
          <FormSelect :model-value="view" compact @update:model-value="selectView">
            <option v-for="(_, id) in billingViews" :key="id" :value="id">{{ viewTitle(id) }}</option>
          </FormSelect>
        </label>
        <label v-if="accountDeviceMode" class="billing-field">
          <span>{{ t('gateway.billingAccount') }}</span>
          <FormSelect v-model="filters.providerAccountId" compact :disabled="!providerAccounts.length">
            <option value="">{{ t('gateway.billingAllAccounts') }}</option>
            <option v-for="account in providerAccounts" :key="account.id" :value="account.id">{{ providerAccountLabel(account.id) }}</option>
          </FormSelect>
        </label>
        <label class="billing-field">
          <span>{{ t(accountDeviceMode ? 'gateway.billingDevice' : breakdownInfo.label) }}</span>
          <FormSelect v-model="filters.accountId" compact :disabled="!selectableDevices.length">
            <option value="">{{ t(breakdownInfo.all) }}</option>
            <option v-for="account in selectableDevices" :key="account.id" :value="account.id">{{ accountLabel(account.id) }}</option>
          </FormSelect>
        </label>
        <label class="billing-field">
          <span>{{ t('gateway.usageModel') }}</span>
          <FormSelect v-model="filters.modelId" compact :disabled="!models.length">
            <option value="">{{ t('gateway.billingAllModels') }}</option>
            <option v-for="model in models" :key="model" :value="model">{{ model }}</option>
          </FormSelect>
        </label>
        <label v-if="taskView" class="billing-field">
          <span>{{ t('gateway.billingDate') }}</span>
          <FormTextInput :model-value="activeTaskDay" type="date" :min="calendar[0]" :max="calendar[calendar.length - 1]"
            compact :disabled="!report" @change="taskDay = $event" />
        </label>
        <ActionButton v-else compact :aria-controls="controlsId" :aria-expanded="openControls === 'dates'" :disabled="!report"
          @click="toggleControls('dates')">
          {{ t('gateway.billingDateRange') }}
          <span v-if="filters.from || filters.to" class="billing-date-value">{{ filters.from?.slice(5) || '…' }} – {{ filters.to?.slice(5) || '…' }}</span>
        </ActionButton>
        <label v-if="view === 'accounts'" class="billing-field">
          <span>{{ t('gateway.billingMetric') }}</span>
          <FormSelect :model-value="metric" compact @update:model-value="selectMetric">
            <option v-for="(label, value) in billingMetrics" :key="value" :value="value">{{ t(label) }}</option>
          </FormSelect>
        </label>
        <ActionButton v-else compact :aria-controls="controlsId" :aria-expanded="openControls === 'grouping'"
          @click="toggleControls('grouping')">{{ t('gateway.billingGroup') }}</ActionButton>
        <div class="billing-actions">
          <ActionButton v-if="!taskView || activeTaskDay !== today" compact :disabled="!today || loading" @click="inspectToday">
            {{ t('gateway.billingTodayTasks') }}
          </ActionButton>
          <ActionButton v-if="filtered" compact @click="clearFilters">{{ t('gateway.billingClearFilters') }}</ActionButton>
          <ActionButton compact :disabled="loading" @click="loadReport">{{ t('common.refresh') }}</ActionButton>
        </div>
      </div>

      <div :id="controlsId" :hidden="!openControls" class="billing-control-panel">
        <template v-if="openControls === 'dates'">
          <label class="billing-field">
            <span>{{ t('gateway.billingStartDate') }}</span>
            <FormTextInput :model-value="filters.from" type="date" :min="calendar[0]" :max="calendar[calendar.length - 1]"
              compact :disabled="!report" @change="filters.from = $event" />
          </label>
          <label class="billing-field">
            <span>{{ t('gateway.billingEndDate') }}</span>
            <FormTextInput :model-value="filters.to" type="date" :min="calendar[0]" :max="calendar[calendar.length - 1]"
              compact :disabled="!report" @change="filters.to = $event" />
          </label>
        </template>
        <template v-else-if="openControls === 'grouping'">
          <label class="billing-field">
            <span>{{ t('gateway.billingGroup') }}</span>
            <FormSelect :model-value="groupBy" compact @update:model-value="selectGroup">
              <option value="">{{ t('gateway.billingUngrouped') }}</option>
              <option v-for="column in billingColumns" :key="column.field" :value="column.field">{{ t(column.label) }}</option>
            </FormSelect>
          </label>
          <label v-if="groupBy" class="billing-field">
            <span>{{ t('gateway.billingSubgroup') }}</span>
            <FormSelect :model-value="thenGroupBy" compact @update:model-value="thenGroupBy = groupField($event)">
              <option value="">{{ t('gateway.billingUngrouped') }}</option>
              <option v-for="column in billingColumns" :key="column.field" :value="column.field" :disabled="column.field === groupBy">{{ t(column.label) }}</option>
            </FormSelect>
          </label>
        </template>
      </div>
    </header>

    <p v-if="loading || taskLoading" class="billing-state" role="status">{{ t('common.loading') }}</p>
    <p v-else-if="error || taskError" class="billing-state billing-error" role="alert">{{ appErrorMessage(error || taskError) }}</p>
    <p v-else-if="!taskView && invalidRange" class="billing-state billing-error" role="alert">{{ t('gateway.billingInvalidRange') }}</p>
    <template v-else-if="report">
      <div v-if="unavailableDevices?.length || totals.missingUsageRequestCount || costNotice" class="billing-notices">
        <details v-if="unavailableDevices?.length">
          <summary>{{ t('gateway.billingDevicesUnavailable', { count: unavailableDevices.length }) }}</summary>
          <ul>
            <li v-for="device in unavailableDevices" :key="device.id">
              {{ device.name }} · {{ t(deviceStatusLabels[device.reason]) }}
            </li>
          </ul>
        </details>
        <p v-if="totals.missingUsageRequestCount">{{ t('gateway.usageMissing', { count: totals.missingUsageRequestCount }) }}</p>
        <p v-if="costNotice" :data-cost-coverage="costSummary?.coverage">{{ costNotice }}</p>
      </div>
      <p v-if="view === 'accounts' && !comparisonAccounts.length" class="billing-state">{{ t('gateway.billingNoRecords') }}</p>
      <GatewayBillingComparison v-else-if="view === 'accounts'" :records="records" :dates="visibleDates"
        :accounts="comparisonAccounts" :label="viewTitle(view)" :metric="metric" :total-label="totalLabel" @inspect="inspectDay" />
      <GatewayBillingGrid v-else :key="view" :records="records" :totals="totals" :dimensions="groupDimensions"
        :account-label="accountLabel" :provider-account-label="providerAccountLabel" :task-label="taskLabel"
        :columns="billingColumns" :initial-sort="billingViews[view].sort" :total-label="totalLabel"
        :show-cost="showCost" :inspect-dates="view === 'daily'" @inspect="inspectDay" />
    </template>
  </section>
</template>

<style scoped src="./GatewayUsagePanel.css"></style>

<script setup lang="ts">
import { computed } from 'vue'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import type { ProviderAccountActions, ProviderAccountRow } from './providerAccountPanel'

const props = defineProps<{
  title: string
  actions: ProviderAccountActions
  rows: ProviderAccountRow[]
  disabled: boolean
  summary?: string
  detail?: string
  error?: string | null
  hint?: string
  message?: string
  select: (id: string) => void
  selectLabel?: string
  remove: (id: string) => void
}>()
const order = ['add', 'sync', 'importLocal'] as const
const toolbar = computed(() => order.flatMap(id => {
  const action = props.actions[id]
  return action ? [{ id, ...action }] : []
}))
</script>

<template>
  <section class="oauth-status-field" :aria-label="title">
    <span>{{ title }}</span>
    <div class="oauth-status-card">
      <div v-if="toolbar.length" class="provider-account-actions" role="group" :aria-label="title">
        <ActionButton v-for="action in toolbar" :key="action.id" :data-action="action.id"
          :disabled="disabled" :title="action.title" :aria-expanded="action.expanded" @click="action.run()">
          {{ action.label }}
        </ActionButton>
      </div>
      <strong v-if="summary">{{ summary }}</strong>
      <small v-if="detail">{{ detail }}</small>
      <small v-if="rows.length">{{ t('settingsDetail.accountCount', { count: rows.length }) }}</small>
    </div>
    <small v-if="hint">{{ hint }}</small>
    <small v-if="message" role="status">{{ message }}</small>
    <div v-if="error" class="oauth-status-card">
      <small role="alert">{{ error }}</small>
      <slot name="recovery" />
    </div>
    <div v-if="$slots.details" class="oauth-status-card"><slot name="details" /></div>
    <div v-if="rows.length" class="oauth-account-list">
      <div v-for="row in rows" :key="row.id" class="oauth-account-row">
        <span>{{ row.label }}</span>
        <small>{{ row.description }}</small>
        <ActionButton v-if="!row.selected" :disabled="disabled" @click="select(row.id)">{{ selectLabel || t('settingsDetail.selectAccount') }}</ActionButton>
        <slot name="row-actions" :row="row" />
        <DangerButton :disabled="disabled" @click="remove(row.id)">{{ t('common.remove') }}</DangerButton>
        <slot name="row-details" :row="row" />
      </div>
    </div>
  </section>
</template>

<style scoped src="./providerAccountPanel.css"></style>

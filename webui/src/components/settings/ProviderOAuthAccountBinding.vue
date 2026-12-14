<script setup lang="ts">
import { computed } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import type { CodexAuthStatus } from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'

const props = defineProps<{
  targetLabel: string
  selectedAccountId: string
  busy: boolean
  status: CodexAuthStatus | null
  error: string
}>()

const emit = defineEmits<{
  account: [accountId: string]
  manage: []
}>()

const oauthAccounts = computed(() =>
  (props.status?.accounts ?? []).filter(account => account.kind === 'oauth'),
)

function accountLabel(account: { alias?: string; identity?: string; id: string }) {
  return account.alias || account.identity || account.id
}

const activeAccount = computed(() =>
  oauthAccounts.value.find(account => account.active) ?? null,
)

const defaultOptionLabel = computed(() => (
  activeAccount.value
    ? t('settingsDetail.followGlobalDefaultAccount', { account: accountLabel(activeAccount.value) })
    : t('settingsDetail.followGlobalDefaultUnset')
))

const hasStaleSelection = computed(() =>
  Boolean(props.selectedAccountId)
  && !oauthAccounts.value.some(account => account.id === props.selectedAccountId),
)

const displayError = computed(() => appErrorMessage(props.error || props.status?.error))
</script>

<template>
  <section class="oauth-binding" :aria-label="t('settingsDetail.boundOAuthAccount')">
    <span class="oauth-binding__label">{{ t('settingsDetail.boundOAuthAccount') }}</span>
    <div class="oauth-binding__controls">
      <FormSelect
        :model-value="selectedAccountId"
        :disabled="busy"
        @change="emit('account', $event)"
      >
        <option value="">{{ defaultOptionLabel }}</option>
        <option v-if="hasStaleSelection" :value="selectedAccountId">
          {{ t('settingsDetail.missingBoundAccount', { id: selectedAccountId }) }}
        </option>
        <option v-for="account in oauthAccounts" :key="account.id" :value="account.id">
          {{ accountLabel(account) }}{{ account.active ? ` · ${t('settingsDetail.globalActiveAccount')}` : '' }}
        </option>
      </FormSelect>
      <ActionButton compact type="button" @click="emit('manage')">
        {{ t('settingsDetail.manageAccountsEntry', { label: targetLabel }) }}
      </ActionButton>
    </div>
    <small class="oauth-binding__hint">
      {{ oauthAccounts.length
        ? t('settingsDetail.oauthBindingHint')
        : t('settingsDetail.oauthBindingEmptyHint', { label: targetLabel }) }}
    </small>
    <small v-if="displayError" role="alert" class="oauth-binding__error">{{ displayError }}</small>
  </section>
</template>

<style scoped>
.oauth-binding {
  display: grid;
  gap: 6px;
  padding: 10px 12px;
  border: 1px solid rgba(148, 163, 184, 0.24);
  border-radius: 8px;
  background: var(--ui-control-background, var(--bg-primary));
  font-size: 12px;
}

.oauth-binding__label {
  color: var(--settings-ink, var(--text-primary));
  font-weight: 500;
}

.oauth-binding__controls {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 8px;
}

.oauth-binding__hint {
  color: var(--settings-muted, var(--text-secondary));
}

.oauth-binding__error {
  color: var(--accent-red);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

@container (max-width: 540px) {
  .oauth-binding__controls {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>

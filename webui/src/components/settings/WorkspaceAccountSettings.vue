<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { onMounted, ref } from 'vue'
import { t } from '../../i18n'
import { listWorkspaceAccounts, saveDeviceAccountPassword, saveWorkspaceAccount,
  type WorkspaceAccount, type WorkspaceDeviceAccount } from '../../workspaceAccountsApi'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

const accounts = ref<WorkspaceAccount[]>([])
const current = ref<WorkspaceDeviceAccount | null>(null)
const passwordVisible = ref(false)
const editingDevice = ref(false)
const devicePassword = ref('')
const draft = ref<WorkspaceAccount>({ username: '', developer: false })
const editing = ref(false)
const password = ref('')
const busy = ref(false)
const error = ref('')

function edit(account?: WorkspaceAccount) {
  editing.value = !!account
  draft.value = account ? { ...account } : { username: '', developer: false }
  password.value = ''
  error.value = ''
}

async function load() {
  passwordVisible.value = false
  busy.value = true
  error.value = ''
  try {
    const result = await listWorkspaceAccounts()
    accounts.value = result.accounts
    current.value = result.current_account
  }
  catch (cause) { error.value = cause instanceof Error ? cause.message : String(cause) }
  finally { busy.value = false }
}

function closeDevicePassword() {
  editingDevice.value = false
  devicePassword.value = ''
}

async function saveDevicePassword() {
  passwordVisible.value = false
  busy.value = true
  error.value = ''
  try {
    current.value = await saveDeviceAccountPassword(devicePassword.value)
    closeDevicePassword()
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}

async function save() {
  busy.value = true
  error.value = ''
  try {
    const saved = await saveWorkspaceAccount({ ...draft.value, username: draft.value.username.trim() }, password.value, !editing.value)
    accounts.value = [...accounts.value.filter(account => account.username !== saved.username), saved]
      .sort((left, right) => left.username.localeCompare(right.username))
    edit()
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally { busy.value = false }
}

onMounted(load)
</script>

<template>
  <section class="workspace-account-settings">
    <section v-if="current" class="current-account">
      <header>
        <h3>{{ t('account.current') }}</h3>
        <ActionButton v-if="!editingDevice" compact :disabled="busy" @click="editingDevice = true">{{ t('account.changePassword') }}</ActionButton>
      </header>
      <dl>
        <div><dt>{{ t('access.username') }}</dt><dd>{{ current.username }}</dd></div>
        <div><dt>{{ t('account.id') }}</dt><dd>{{ current.id ?? t(current.enrollment_state === 'approved' ? 'account.idAwaitingCoordinator' : 'account.idPending') }}</dd></div>
        <div>
          <dt>{{ t('account.password') }}</dt>
          <dd v-if="current.initial_password" class="current-password">
            <span>{{ passwordVisible ? current.initial_password : '********' }}</span>
            <ActionButton compact icon :aria-pressed="passwordVisible"
              :aria-label="t(passwordVisible ? 'account.hidePassword' : 'account.showPassword')"
              :title="t(passwordVisible ? 'account.hidePassword' : 'account.showPassword')" @click="passwordVisible = !passwordVisible">
              <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
                <path d="M2 12s3.6-6 10-6 10 6 10 6-3.6 6-10 6S2 12 2 12Z" />
                <circle cx="12" cy="12" r="2.5" />
                <path v-if="passwordVisible" d="m4 4 16 16" />
              </svg>
            </ActionButton>
          </dd>
          <dd v-else>{{ t('account.passwordSet') }}</dd>
        </div>
      </dl>
      <form v-if="editingDevice" @submit.prevent="saveDevicePassword">
        <label>{{ t('account.newPassword') }}
          <FormTextInput v-model="devicePassword" type="password" minlength="8" maxlength="256" autocomplete="new-password" required />
        </label>
        <div class="account-actions">
          <ActionButton compact :disabled="busy" @click="closeDevicePassword">{{ t('common.cancel') }}</ActionButton>
          <ActionButton variant="primary" compact type="submit" :disabled="busy || devicePassword.length < 8">{{ t('common.save') }}</ActionButton>
        </div>
      </form>
    </section>
    <h3>{{ t(current ? 'account.otherAccounts' : 'access.users') }}</h3>
    <ul v-if="accounts.length">
      <li v-for="account in accounts" :key="account.username">
        <span><strong>{{ account.username }}</strong><small>{{ t(account.developer ? 'account.administrator' : 'account.member') }}</small></span>
        <ActionButton compact :disabled="busy" @click="edit(account)">{{ t('account.edit') }}</ActionButton>
      </li>
    </ul>
    <p v-else-if="!busy">{{ t(current ? 'account.noOtherAccounts' : 'account.empty') }}</p>
    <form @submit.prevent="save">
      <label>{{ t('access.username') }}
        <FormTextInput v-model="draft.username" :readonly="editing" maxlength="100" autocomplete="off" required />
      </label>
      <label>{{ t('account.password') }}
        <FormTextInput v-model="password" type="password" minlength="8" maxlength="256" autocomplete="new-password"
          :placeholder="editing ? t('account.keepPassword') : t('account.passwordLength')" :required="!editing" />
      </label>
      <label>{{ t('account.role') }}
        <FormSelect :model-value="draft.developer ? 'developer' : 'member'" @update:model-value="draft.developer = $event === 'developer'">
          <option value="member">{{ t('account.member') }}</option>
          <option value="developer">{{ t('account.administrator') }}</option>
        </FormSelect>
      </label>
      <div class="account-actions">
        <ActionButton v-if="editing" compact :disabled="busy" @click="edit()">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" compact type="submit" :disabled="busy || !draft.username.trim() || (!editing && password.length < 8)">
          {{ t(editing ? 'common.save' : 'account.add') }}
        </ActionButton>
      </div>
    </form>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
  </section>
</template>

<style scoped>
.workspace-account-settings { display: grid; gap: 12px; border: 1px solid var(--settings-line); border-radius: 10px; padding: 14px; }
.current-account { display: grid; gap: 10px; padding-bottom: 12px; border-bottom: 1px solid var(--settings-line); }
.current-account header { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.current-account dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(135px, 100%), 1fr)); gap: 8px; margin: 0; }
.current-account dl > div { display: grid; gap: 3px; padding: 8px 10px; border-radius: 6px; background: var(--settings-card); }
.current-account dt { color: var(--text-secondary); }
.current-account dd { margin: 0; font-weight: 600; overflow-wrap: anywhere; }
.current-password { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
h3, p, ul { margin: 0; }
ul { list-style: none; display: grid; gap: 5px; padding: 0; }
li { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 8px 10px; border-radius: 6px; background: var(--settings-card); }
li > span { display: grid; gap: 5px; overflow-wrap: anywhere; }
small, p { color: var(--text-secondary); }
p[role=alert] { color: var(--ui-danger-text); }
form { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(140px, 100%), 1fr)); align-items: end; gap: 10px; }
label { display: grid; gap: 6px; }
.account-actions { display: flex; flex-wrap: wrap; gap: 6px; }
</style>

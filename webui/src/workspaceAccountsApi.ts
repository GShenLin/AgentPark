import { getActiveApiBase, requestApiJson } from './api'
import { isRemoteBoard } from './portal/environment'

export type WorkspaceAccount = { username: string; developer: boolean }
export type WorkspaceDeviceAccount = {
  username: string; id: string | null; initial_password: string | null; enrollment_state: string | null
}

export function canSignInToWorkspace() {
  return !isRemoteBoard() && new URL(getActiveApiBase() || window.location.origin, window.location.href).origin === window.location.origin
}

export function signInToWorkspace(username: string, password: string) {
  return requestApiJson(getActiveApiBase(), '/api/access/session', {
    method: 'POST', body: JSON.stringify({ username, password }),
  }) as Promise<{ ok: true }>
}

export function signOutFromWorkspace() {
  return requestApiJson(getActiveApiBase(), '/api/access/session', { method: 'DELETE' }) as Promise<{ ok: true }>
}

export function listWorkspaceAccounts() {
  return requestApiJson(getActiveApiBase(), '/api/access/accounts') as Promise<{
    accounts: WorkspaceAccount[]; current_account: WorkspaceDeviceAccount | null
  }>
}

export function saveDeviceAccountPassword(password: string) {
  return requestApiJson(getActiveApiBase(), '/api/access/device-account', {
    method: 'PUT', body: JSON.stringify({ password }),
  }) as Promise<WorkspaceDeviceAccount>
}

export function saveWorkspaceAccount(account: WorkspaceAccount, password: string, creating: boolean) {
  return requestApiJson(getActiveApiBase(), '/api/access/accounts', {
    method: creating ? 'POST' : 'PUT',
    body: JSON.stringify({ ...account, ...(password ? { password } : {}) }),
  }) as Promise<WorkspaceAccount>
}

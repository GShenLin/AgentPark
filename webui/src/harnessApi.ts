import { getActiveApiBase, requestApiJson } from './api'

export type HarnessInfo = {
  id: string
  name: string
  node_type: string
  package: string
  executable: string
  transport: string
  homepage: string
  session_support: string
  installation: 'npm' | 'hermes-python' | 'antigravity-native' | 'builtin' | 'external'
  status: 'missing' | 'ready' | 'busy' | 'error'
  source: 'managed' | 'external' | 'none' | 'builtin'
  version: string
  installed_version: string
  latest_version: string
  update_status: 'unchecked' | 'available' | 'current' | 'error'
  update_error: string
  executable_path: string
  error: string
  can_uninstall: boolean
  can_upgrade: boolean
  upgrade_error: string
  needs_node_runtime?: boolean
  can_launch_terminal?: boolean
  supports_plugins?: boolean
}

export type HarnessPluginAction = 'install' | 'uninstall' | 'enable' | 'disable' | 'update'

export type CliPluginItem = {
  id: string
  name: string
  version: string
  description: string
  source: string
  installed: boolean
  enabled: boolean
  removable: boolean
  toggleable: boolean
  updatable: boolean
  installable: boolean
  install_spec: string
  supported_platform: boolean
  platform_note: string
  category: string
  path: string
}

export type CliPluginCapabilities = {
  can_install: boolean
  can_uninstall: boolean
  can_toggle: boolean
  can_update: boolean
  install_placeholder: string
  profiles: string[]
  active_profile: string
}

export type CliPluginCatalog = {
  harness_id: string
  supported: boolean
  capabilities: CliPluginCapabilities
  plugins: CliPluginItem[]
  warnings: string[]
}

export type CliPluginOperationResult = {
  harness_id: string
  action: HarnessPluginAction
  target: string
  output: string
  restart_required: boolean
  catalog: CliPluginCatalog
}

export type HarnessTerminalLaunchResult = {
  kind: 'terminal' | 'manual'
  harness_id: string
  pid?: number
  command: string
  cwd: string
}

export type HarnessJob = {
  id: string
  harness_id: string
  action: 'install' | 'upgrade' | 'uninstall' | 'prepare_runtime'
  status: 'running' | 'completed' | 'failed'
  error: string
  output: string
  harness?: HarnessInfo
  restore_errors?: { node_id: string; error: string }[]
  restored_count?: number
}

export type HarnessProcessState = 'stopped' | 'starting' | 'ready' | 'running' | 'stopping' | 'error'
export type HarnessSharedSession = {
  graph_id: string
  node_id: string
  session_id: string
  session_title?: string
  state: HarnessProcessState
  idle_seconds?: number
}
export type HarnessProcess = {
  harness_id: string
  graph_id: string
  node_id: string
  state: HarnessProcessState
  error: string
  session_id?: string
  session_title?: string
  pid?: number | null
  process_id?: string
  shared?: boolean
  attached?: boolean
  idle_seconds?: number
  sessions?: HarnessSharedSession[]
}
export const harnessNodeTypes = new Set([
  'codex_node', 'claude_node', 'openclaw_node', 'deepseek_harness_node', 'minimax_code_node',
  'opencode_node', 'antigravity_node', 'gemini_cli_node', 'pi_node', 'hermes_agent_node', 'acp_agent_node',
])
export type AcpConfig = { target: string; selections: Record<string, string | boolean> }
export type AcpTargetOption = {
  value: string
  label: string
  status: 'ready' | 'busy' | 'error'
  error: string
}
export type AcpField = {
  id: string
  type?: 'select' | 'boolean' | 'text'
  label: string
  current: string | boolean
  options?: { value: string; label: string }[]
}
export function listAcpTargets(): Promise<{ targets: AcpTargetOption[] }> {
  return requestApiJson(getActiveApiBase(), '/api/acp/targets', { cache: 'no-store' })
}
export function discoverAcp(config: AcpConfig, change?: [string, string | boolean]): Promise<{fields: AcpField[]}> {
  return requestApiJson(getActiveApiBase(), '/api/acp/controls', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ config, change }),
  })
}
export function listHarnessProcesses(id: string): Promise<{ processes: HarnessProcess[] }> {
  return requestApiJson(getActiveApiBase(), `/api/harnesses/${encodeURIComponent(id)}/processes`)
}
export function stopHarnessProcess(
  id: string,
  payload: { process_id?: string; graph_id?: string; node_id?: string; session_id?: string },
): Promise<{ harness_id: string; stopped: boolean; processes: HarnessProcess[] }> {
  return requestApiJson(getActiveApiBase(), `/api/harnesses/${encodeURIComponent(id)}/processes/stop`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  })
}
export function cleanupIdleHarnessProcesses(
  id: string,
): Promise<{ harness_id: string; closed_count: number; processes: HarnessProcess[] }> {
  return requestApiJson(getActiveApiBase(), `/api/harnesses/${encodeURIComponent(id)}/processes/cleanup-idle`, {
    method: 'POST',
  })
}
export function listGraphHarnessProcesses(
  graphId: string,
  nodeIds?: string[],
): Promise<{ graph_id: string; processes: HarnessProcess[] }> {
  const query = nodeIds && nodeIds.length > 0 ? `?node_ids=${encodeURIComponent(nodeIds.join(','))}` : ''
  return requestApiJson(getActiveApiBase(), `/api/graphs/${encodeURIComponent(graphId)}/harness-processes${query}`)
}
export function getHarnessProcess(nodeId: string, graphId: string): Promise<HarnessProcess> {
  return requestApiJson(getActiveApiBase(), `/api/nodes/instances/${encodeURIComponent(nodeId)}/harness-process?graph_id=${encodeURIComponent(graphId)}`)
}
export function controlHarnessProcess(nodeId: string, graphId: string, action: 'start' | 'stop'): Promise<HarnessProcess> {
  return requestApiJson(getActiveApiBase(), `/api/nodes/instances/${encodeURIComponent(nodeId)}/harness-process?graph_id=${encodeURIComponent(graphId)}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action }),
  })
}

export function listHarnesses(): Promise<{ harnesses: HarnessInfo[]; jobs: HarnessJob[] }> {
  return requestApiJson(getActiveApiBase(), '/api/harnesses')
}
export function checkHarness(id: string): Promise<HarnessInfo> {
  return requestApiJson(getActiveApiBase(), `/api/harnesses/${encodeURIComponent(id)}`)
}
export function operateHarness(id: string, action: HarnessJob['action']): Promise<HarnessJob> {
  return requestApiJson(getActiveApiBase(), `/api/harnesses/${encodeURIComponent(id)}/operations`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ action }),
  })
}
export function getHarnessJob(id: string): Promise<HarnessJob> {
  return requestApiJson(getActiveApiBase(), `/api/harness-jobs/${encodeURIComponent(id)}`)
}
export function listHarnessPlugins(id: string, options?: { profile?: string; locale?: string }): Promise<CliPluginCatalog> {
  const params = new URLSearchParams()
  if (options?.profile) params.set('profile', options.profile)
  if (options?.locale) params.set('locale', options.locale)
  const suffix = params.toString() ? `?${params.toString()}` : ''
  return requestApiJson(getActiveApiBase(), `/api/harnesses/${encodeURIComponent(id)}/plugins${suffix}`, { cache: 'no-store' })
}
export function operateHarnessPlugin(
  id: string,
  payload: { action: HarnessPluginAction; target: string; profile?: string; locale?: string },
): Promise<CliPluginOperationResult> {
  return requestApiJson(getActiveApiBase(), `/api/harnesses/${encodeURIComponent(id)}/plugins/operations`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    cache: 'no-store',
  })
}
export function launchHarnessTerminal(
  id: string,
  payload?: { cwd?: string; profile?: string },
): Promise<HarnessTerminalLaunchResult> {
  return requestApiJson(getActiveApiBase(), `/api/harnesses/${encodeURIComponent(id)}/launch-terminal`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload ?? {}),
    cache: 'no-store',
  })
}

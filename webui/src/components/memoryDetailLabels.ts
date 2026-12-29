import { t } from '../i18n'
import type { ParsedFilePatch } from '../utils/responseMetadataDiff'

const statusKeys = new Map([
  ['queued', 'memory.status.queued'],
  ['pending', 'memory.status.pending'],
  ['running', 'memory.status.running'],
  ['in_progress', 'memory.status.in_progress'],
  ['completed', 'memory.status.completed'],
  ['success', 'memory.status.success'],
  ['incomplete', 'memory.status.incomplete'],
  ['failed', 'memory.status.failed'],
  ['error', 'common.error'],
  ['cancelled', 'memory.status.cancelled'],
  ['stopped', 'memory.status.stopped'],
  ['stopping', 'common.stopping'],
  ['timeout', 'memory.status.timeout'],
  ['declined', 'memory.status.declined'],
  ['rejected', 'memory.status.rejected'],
  ['permission_denied', 'memory.status.permission_denied'],
  ['policy_denied', 'memory.status.permission_denied'],
])

const DECLINED_STATUSES = new Set(['declined', 'rejected', 'permission_denied', 'policy_denied', 'denied'])
const POLICY_DECLINED_STATUSES = new Set(['permission_denied', 'policy_denied'])
const FAILED_STATUSES = new Set(['failed', 'error', 'timeout'])
const SUCCEEDED_STATUSES = new Set(['completed', 'success'])

export type CommandOutcomeKind = 'declined' | 'failed' | 'succeeded' | 'neutral'

export type CommandOutcome = {
  kind: CommandOutcomeKind
  declinedByPolicy: boolean
  exitCode: number | null
  reason: string
  status: string
}

export function memoryStatusLabel(value: unknown) {
  const status = String(value ?? '').trim()
  const key = statusKeys.get(status.toLowerCase())
  return key ? t(key) : status
}

function readExitCode(record: Record<string, unknown>): number | null {
  const raw = record.returncode ?? record.exit_code ?? record.exitCode
  if (typeof raw === 'number' && Number.isFinite(raw)) return Math.trunc(raw)
  if (typeof raw === 'string' && raw.trim() !== '') {
    const parsed = Number(raw.trim())
    if (Number.isFinite(parsed)) return Math.trunc(parsed)
  }
  return null
}

function readDeclineReason(primary: Record<string, unknown>, fallback?: Record<string, unknown>): string {
  const candidates = [
    primary.decline_reason,
    primary.reason,
    primary.error,
    primary.message,
    fallback?.decline_reason,
    fallback?.reason,
    fallback?.error,
  ]
  for (const candidate of candidates) {
    const text = String(candidate ?? '').trim()
    if (text) return text
  }
  return ''
}

export function classifyCommandOutcome(
  output: Record<string, unknown>,
  command?: Record<string, unknown>,
): CommandOutcome {
  const status = String(output.status ?? command?.status ?? '').trim().toLowerCase()
  const decision = String(output.decision ?? command?.decision ?? '').trim().toLowerCase()
  const declinedBy = String(output.declined_by ?? command?.declined_by ?? '').trim().toLowerCase()
  const explicitlyDeclined = output.declined === true
    || command?.declined === true
    || DECLINED_STATUSES.has(status)
    || decision === 'deny'
    || decision === 'declined'
    || decision === 'rejected'

  if (explicitlyDeclined) {
    const declinedByPolicy = declinedBy === 'policy'
      ? true
      : declinedBy === 'user'
        ? false
        : POLICY_DECLINED_STATUSES.has(status)
    return {
      kind: 'declined',
      declinedByPolicy,
      exitCode: null,
      reason: readDeclineReason(output, command),
      status: status || (declinedByPolicy ? 'permission_denied' : 'declined'),
    }
  }

  const exitCode = readExitCode(output) ?? (command ? readExitCode(command) : null)
  if (exitCode !== null && exitCode !== 0) {
    return { kind: 'failed', declinedByPolicy: false, exitCode, reason: '', status: status || 'failed' }
  }
  if (FAILED_STATUSES.has(status)) {
    return { kind: 'failed', declinedByPolicy: false, exitCode, reason: '', status }
  }
  if (exitCode === 0 || SUCCEEDED_STATUSES.has(status)) {
    return { kind: 'succeeded', declinedByPolicy: false, exitCode, reason: '', status: status || 'completed' }
  }
  return { kind: 'neutral', declinedByPolicy: false, exitCode, reason: '', status }
}

const operationKeys = {
  create_file: 'memory.file.operation.create',
  update_file: 'memory.file.operation.update',
  delete_file: 'memory.file.operation.delete',
} satisfies Record<ParsedFilePatch['operation'], string>

export function memoryFileOperationLabel(value: unknown) {
  const operation = String(value ?? '').trim()
  if (operation === 'create_file' || operation === 'update_file' || operation === 'delete_file') {
    return t(operationKeys[operation])
  }
  return operation
}

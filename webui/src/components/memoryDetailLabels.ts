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
])

export function memoryStatusLabel(value: unknown) {
  const status = String(value ?? '').trim()
  const key = statusKeys.get(status.toLowerCase())
  return key ? t(key) : status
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

import { t } from '../i18n'
import type { Device, Enrollment } from './portalDirectoryTypes'

interface Directory {
  devices: Device[]
  enrollments: Enrollment[]
  bound_device_id: string | null
  personal_account?: string
  password_account?: boolean
  administrator: boolean
}

export class CoordinatorUnavailable extends Error {}

export async function readPortalDirectory() {
  let response: Response
  try {
    response = await fetch('/portal/api/devices', { cache: 'no-store', signal: AbortSignal.timeout(10000) })
  } catch (cause) {
    throw new CoordinatorUnavailable(`${t('mobile.deviceDirectoryUnavailable')} ${String(cause)}`)
  }
  if (response.status === 401 || response.status === 403) return { response, directory: null }
  if (response.status >= 500) throw new CoordinatorUnavailable(t('mobile.deviceDirectoryUnavailable'))
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`)
  const directory: Directory = await response.json()
  const boundId = directory.bound_device_id
  if (!Array.isArray(directory.devices) || !Array.isArray(directory.enrollments) ||
      (boundId !== null && (typeof boundId !== 'string' || !/^[a-f0-9]{64}$/.test(boundId)))) {
    throw new Error('设备列表格式无效。')
  }
  return { response, directory }
}

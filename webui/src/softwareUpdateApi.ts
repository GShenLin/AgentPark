import { getActiveApiBase, requestApiJson } from './api'

export type SoftwareUpdateJob = { id: string; phase: string; index?: number; total?: number; version?: number; error?: string }
export type SoftwareUpdateInfo = { available: boolean; version: number | null; job: SoftwareUpdateJob | null }

export function getSoftwareUpdateInfo() {
  return requestApiJson(getActiveApiBase(), '/api/system/update') as Promise<SoftwareUpdateInfo>
}

import { getActiveApiBase, requestApiJson } from './api'
import type { SessionTarget } from './nodeSessionsApi'

export type CronSchedule =
  | { kind: 'at'; at: string }
  | { kind: 'every'; seconds: number; repeat: boolean }
  | { kind: 'cron'; expression: string; timezone: string }

export type CronAttachment = {
  path: string; name: string; kind: string; mime: string
}
export type CronWorkspace = { path: string; worker_id: string }
export type CronJobSettings = { name: string; prompt: string; schedule: CronSchedule; attachments: CronAttachment[]; workspace?: CronWorkspace }
export type CronJob = Omit<CronJobSettings, 'workspace'> & {
  id: string; revision: number; enabled: boolean; next_run: number | null; workspace: CronWorkspace | null
}
export type CronRun = {
  id: string; job_id: string; name: string; scheduled_at: number
  status: 'pending' | 'running' | 'completed' | 'failed' | 'cancelled'; error: string | null
}
export type NodeCronJobs = { jobs: CronJob[]; recent_runs: CronRun[] }

export function cronWorkerId(node: Record<string, unknown> | null | undefined): string | null {
  if (!node) return null
  const remote = /^(1|true|yes|on|enabled)$/i.test(String(node.remote_enabled ?? '').trim())
  return remote ? String(node.remote_worker_id ?? '').trim() || null : ''
}

function scheduleRequest<T>(target: SessionTarget, method: string, body?: object, remove?: CronJob): Promise<T> {
  const query = new URLSearchParams({ graph_id: target.graphId })
  if (remove) query.set('expected_revision', String(remove.revision))
  const suffix = remove ? `/${encodeURIComponent(remove.id)}` : ''
  return requestApiJson(getActiveApiBase(), `/api/nodes/instances/${encodeURIComponent(target.nodeId)}/schedules${suffix}?${query}`, {
    method, ...(body && { body: JSON.stringify(body) }),
  })
}

export function listNodeCronJobs(target: SessionTarget) {
  return scheduleRequest<NodeCronJobs>(target, 'GET')
}

export function createNodeCronJob(target: SessionTarget, settings: CronJobSettings) {
  return scheduleRequest<CronJob>(target, 'POST', settings)
}

export function updateNodeCronJob(target: SessionTarget, job: CronJob, changes: Partial<CronJobSettings> & { enabled?: boolean }) {
  return scheduleRequest<CronJob>(target, 'PATCH', { job_id: job.id, expected_revision: job.revision, ...changes })
}

export function deleteNodeCronJob(target: SessionTarget, job: CronJob) {
  return scheduleRequest<{ deleted: string }>(target, 'DELETE', undefined, job)
}

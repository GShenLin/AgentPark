import { t } from '../../i18n'
import {
  getProviderLimitTestJob, startProviderLimitTests, startProviderModelDiscovery,
  type ProviderLimitDocument, type ProviderLimitTestJob,
} from '../../settingsApi'

export type ProviderJobRequest = { kind: 'limit_test' } | { kind: 'model_refresh'; providerIds?: string[] }

// The backend serializes channel tests and directory requests. A reused job can
// belong to a different account, so wait for it and submit the requested IDs again.
export async function runProviderJob(request: ProviderJobRequest, observer: {
  disposed: () => boolean
  interval: number
  progress?: (job: ProviderLimitTestJob, result: ProviderLimitDocument | null) => void | Promise<void>
}): Promise<ProviderLimitDocument | undefined> {
  while (!observer.disposed()) {
    let response = request.kind === 'model_refresh'
      ? await startProviderModelDiscovery(30, request.providerIds)
      : await startProviderLimitTests()
    if (observer.disposed()) return
    const waiting = request.kind === 'model_refresh' && response.job.reused === true
    if (request.kind === 'limit_test' && response.job.kind === 'model_refresh') {
      throw new Error(t('settingsDetail.modelRefreshBusy'))
    }
    while (response.job.status === 'running') {
      const update = observer.progress?.(response.job, waiting ? null : response.result)
      if (update) await update
      await new Promise(resolve => window.setTimeout(resolve, observer.interval))
      if (observer.disposed()) return
      response = await getProviderLimitTestJob(response.job.job_id)
      if (observer.disposed()) return
    }
    if (waiting) continue
    if (response.job.status !== 'finished') {
      const key = request.kind === 'model_refresh' ? 'provider.modelDiscoveryFailed' : 'settingsDetail.providerTestFailed'
      throw new Error(response.job.error || t(key))
    }
    return response.result
  }
}

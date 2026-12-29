export type LiveStreamFrame = {
  version: number
  baseVersion: number
  streamType: string
}

export type LiveStreamFrameDecision = {
  status: 'accept' | 'stale' | 'gap'
  frame: LiveStreamFrame
}

export function classifyLiveStreamFrame(
  payload: Record<string, unknown>,
  currentVersion: number,
): LiveStreamFrameDecision {
  const version = Number(payload.version || 0)
  const baseVersion = Number(payload.base_version ?? version - 1)
  const streamType = String(payload.stream_type || 'snapshot').trim().toLowerCase()
  const frame = { version, baseVersion, streamType }
  if (version <= currentVersion) return { status: 'stale', frame }
  if (streamType === 'delta' && baseVersion !== currentVersion) return { status: 'gap', frame }
  return { status: 'accept', frame }
}

export function reconcileLiveStreamVersion(currentVersion: number, snapshotVersion: unknown): number {
  return Math.max(currentVersion, Number(snapshotVersion || 0))
}

export type StreamSnapshotTransition = {
  nextGlobalVersion: number
  gap: Record<string, unknown> | null
  forceGap: boolean
}

export function resolveStreamSnapshotTransition(
  receivedSnapshot: boolean,
  lastGlobalVersion: number,
  snapshotGlobalVersion: number,
): StreamSnapshotTransition {
  if (!receivedSnapshot) {
    return { nextGlobalVersion: snapshotGlobalVersion, gap: null, forceGap: false }
  }
  if (snapshotGlobalVersion < lastGlobalVersion) {
    return {
      nextGlobalVersion: snapshotGlobalVersion,
      gap: {
        event: 'stream_gap',
        reason: 'stream_epoch_reset',
        previous_global_version: lastGlobalVersion,
        global_version: snapshotGlobalVersion,
      },
      forceGap: true,
    }
  }
  if (snapshotGlobalVersion > lastGlobalVersion) {
    return {
      nextGlobalVersion: snapshotGlobalVersion,
      gap: {
        event: 'stream_gap',
        from_global_version: lastGlobalVersion + 1,
        to_global_version: snapshotGlobalVersion,
        global_version: snapshotGlobalVersion,
      },
      forceGap: false,
    }
  }
  return { nextGlobalVersion: lastGlobalVersion, gap: null, forceGap: false }
}

export type CatalogDomain = 'model_list' | 'skills' | 'plugins'

export type CatalogChangedEvent = {
  domain: CatalogDomain
  revision: number
  providerId?: string
  harnessId?: string
  reason?: string
}

const DIRECT_CATALOG_EVENT_DOMAINS: Record<string, CatalogDomain> = {
  model_list_changed: 'model_list',
  'model/list/changed': 'model_list',
  skills_changed: 'skills',
  'skills/changed': 'skills',
  plugins_changed: 'plugins',
  'plugins/changed': 'plugins',
}

function normalizeCatalogDomain(value: unknown): CatalogDomain | null {
  const text = String(value ?? '').trim().toLowerCase()
  if (text === 'model_list' || text === 'models' || text === 'model') return 'model_list'
  if (text === 'skills' || text === 'skill') return 'skills'
  if (text === 'plugins' || text === 'plugin') return 'plugins'
  return null
}

export function parseCatalogChangedEvent(payload: Record<string, unknown>): CatalogChangedEvent | null {
  const eventName = String(payload.event || '').trim().toLowerCase()
  let domain: CatalogDomain | null = null
  if (eventName === 'catalog_changed') {
    domain = normalizeCatalogDomain(payload.topic ?? payload.domain ?? payload.catalog ?? payload.kind)
  } else if (eventName in DIRECT_CATALOG_EVENT_DOMAINS) {
    domain = DIRECT_CATALOG_EVENT_DOMAINS[eventName] ?? null
  }
  if (!domain) return null

  const nested = payload.payload && typeof payload.payload === 'object' && !Array.isArray(payload.payload)
    ? payload.payload as Record<string, unknown>
    : null
  const revisionRaw = payload.revision ?? payload.catalog_revision ?? payload.version ?? payload.global_version ?? 0
  const revision = Number(revisionRaw)
  const providerId = String(payload.provider_id ?? payload.providerId ?? nested?.provider_id ?? '').trim() || undefined
  const harnessId = String(payload.harness_id ?? payload.harnessId ?? nested?.harness_id ?? '').trim() || undefined
  const reason = String(payload.reason ?? '').trim() || undefined

  return {
    domain,
    revision: Number.isFinite(revision) && revision > 0 ? Math.floor(revision) : 0,
    ...(providerId ? { providerId } : {}),
    ...(harnessId ? { harnessId } : {}),
    ...(reason ? { reason } : {}),
  }
}

export function createCatalogRevisionGuard() {
  const latestByScope = new Map<string, number>()

  function keyFor(domain: CatalogDomain, scope = ''): string {
    return scope ? `${domain}:${scope}` : domain
  }

  return {
    accept(event: CatalogChangedEvent): boolean {
      const domainKey = keyFor(event.domain)
      const previous = latestByScope.get(domainKey) ?? 0
      if (event.revision > 0 && event.revision <= previous) return false
      if (event.revision > previous) latestByScope.set(domainKey, event.revision)
      return true
    },
    currentRevision(domain: CatalogDomain, scope = ''): number {
      return latestByScope.get(keyFor(domain, scope)) ?? 0
    },
    reset() {
      latestByScope.clear()
    },
  }
}

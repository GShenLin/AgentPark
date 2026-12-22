import { computed, effectScope, onScopeDispose, ref, watch } from 'vue'
import { ApiHttpError, getActiveApiBase } from '../api'
import { readSessionDraft, saveSessionDraft, type SessionDraftSnapshot, type SessionTarget } from '../nodeSessionsApi'
import { attachmentResource, type MessageAttachment } from './messageAttachments'
import { subscribeAppEvents } from './useAppEventStream'
import { isRemoteBoard } from '../portal/environment'

type Draft = { text: string; attachments: MessageAttachment[]; skills: string[] }
const emptyDraft = (): Draft => ({ text: '', attachments: [], skills: [] })
const emptySnapshot = JSON.stringify(emptyDraft())
const errorText = (error: unknown) => error instanceof Error ? error.message : String(error)

function decode(snapshot: SessionDraftSnapshot): string {
  const { text, attachments, skills } = snapshot.draft
  return JSON.stringify({ text, attachments: attachments.map(file => ({
    name: file.name, path: file.uri, ...(file.kind ? { kind: file.kind } : {}), ...(file.mime ? { mime: file.mime } : {}),
  })), skills })
}

function createDraft(target: SessionTarget, sessionId: string, key: string, base: string, report: (message: string) => void) {
  const scope = effectScope(true)
  const draft = ref(emptyDraft())
  const sending = ref(false)
  const ready = ref(false)
  const problem = ref('')
  const conflicted = ref(false)
  let revision: string | null = null
  let baseline = emptySnapshot
  let users = 0
  let applying = false
  let timer: ReturnType<typeof setTimeout> | undefined
  let io: Promise<void> = Promise.resolve()
  let operationCount = 0

  // Migrate existing local drafts; also keep unacknowledged edits if the window closes.
  const cacheKey = `${key}:pending`
  const snapshot = computed(() => JSON.stringify(draft.value))
  function recover() {
    if (typeof localStorage === 'undefined') return null
    const pending = localStorage.getItem(cacheKey)
    if (pending !== null) return JSON.parse(pending) as { revision: string | null; value: string }
    const legacy = localStorage.getItem(key)
    return legacy === null ? null : { revision: null, value: legacy }
  }
  let recovery: ReturnType<typeof recover> = null
  try {
    recovery = recover()
    if (recovery) draft.value = JSON.parse(recovery.value) as Draft
  } catch (error) { report(`无法读取此会话的本地草稿：${errorText(error)}`) }

  function cache() {
    if (typeof localStorage === 'undefined') return
    try {
      if (snapshot.value !== baseline || recovery) {
        localStorage.setItem(cacheKey, JSON.stringify({ revision: recovery ? recovery.revision : revision, value: snapshot.value }))
      } else localStorage.removeItem(cacheKey)
      if (!recovery) localStorage.removeItem(key)
    } catch (error) { report(`无法保存草稿的本地副本：${errorText(error)}`) }
  }

  function accept(remote: SessionDraftSnapshot, replace: boolean) {
    revision = remote.revision
    baseline = decode(remote)
    if (replace) {
      applying = true
      draft.value = JSON.parse(baseline) as Draft
      applying = false
    }
  }

  function releaseWhenUnused() {
    if (users || sending.value || timer !== undefined || operationCount) return
    scope.stop()
    unsubscribe()
    openDrafts.delete(key)
  }

  function serialize(run: () => Promise<void>) {
    operationCount++
    const next = io.then(run).finally(() => { operationCount--; releaseWhenUnused() })
    io = next.catch(error => { problem.value = errorText(error); report(problem.value) })
    return next
  }

  async function save() {
    if (!ready.value || recovery || baseline === snapshot.value) return
    if (base !== getActiveApiBase()) throw new Error('会话所属服务已切换，未同步的草稿保留在本地。')
    const submitted = snapshot.value
    const value = JSON.parse(submitted) as Draft
    try {
      const result = await saveSessionDraft(target, sessionId, { revision, draft: {
        text: value.text, skills: value.skills, attachments: value.attachments.map(file => attachmentResource(file, 'node-session')),
      } }, base)
      revision = result.revision
      baseline = submitted
      problem.value = ''
      cache()
    } catch (error) {
      if (error instanceof ApiHttpError && error.status === 409) {
        recovery = { revision, value: snapshot.value }
        conflicted.value = true
        cache()
      }
      throw error
    }
  }

  function refresh(useLocal = false, eventRevision?: string) {
    return serialize(async () => {
      if (eventRevision !== undefined && revision === eventRevision) return
      if (ready.value && !useLocal && !recovery && snapshot.value !== baseline) return
      const initial = !ready.value
      if (base !== getActiveApiBase()) return
      const remote = await readSessionDraft(target, sessionId, base)
      if (ready.value && !useLocal && !recovery && snapshot.value !== baseline) return
      const overlap = snapshot.value === decode(remote)
      const keep = useLocal || !!recovery && (remote.revision === recovery.revision || overlap)
      if (keep) recovery = null
      accept(remote, !keep && !recovery)
      ready.value = true
      conflicted.value = !!recovery
      problem.value = recovery ? '会话草稿已在其他窗口修改或发送。本地编辑仍保留。' : ''
      cache()
      if (keep || initial && !recovery) await save()
    })
  }

  const unsubscribe = subscribeAppEvents(event => {
    if (event.event === 'stream_snapshot' || event.event === 'stream_gap') void refresh().catch(() => {})
    if (event.event === 'node_session_draft_changed' && event.graph_id === target.graphId
      && event.node_instance_id === target.nodeId && event.session_id === sessionId && typeof event.draft_revision === 'string') {
      void refresh(false, event.draft_revision).catch(() => {})
    }
  })

  scope.run(() => watch(snapshot, () => {
    if (applying) return
    cache()
    if (!ready.value || recovery) return
    if (timer !== undefined) clearTimeout(timer)
    timer = setTimeout(() => {
      timer = undefined
      void serialize(save).catch(() => {})
    }, 150)
  }, { flush: 'sync' }))
  void refresh().catch(() => {})

  function field<K extends keyof Draft>(name: K) {
    return computed({ get: () => draft.value[name], set: value => { draft.value[name] = value } })
  }

  return {
    retain() {
      users++
      return () => {
        users--
        if (!users && timer !== undefined) {
          clearTimeout(timer)
          timer = undefined
          void serialize(save).catch(() => {})
        }
        releaseWhenUnused()
      }
    },
    text: field('text'), attachments: field('attachments'), skills: field('skills'), sending, ready, problem, conflicted,
    retry: () => ready.value && !recovery && snapshot.value !== baseline ? serialize(save) : refresh(!!recovery),
    async submit(send: (value: Readonly<Draft>, revision: string) => Promise<string>) {
      if (sending.value || !ready.value || recovery) return false
      if (timer !== undefined) { clearTimeout(timer); timer = undefined }
      sending.value = true
      let cleared = false
      try {
        await serialize(async () => {
          const submitted = snapshot.value
          await save()
          if (base !== getActiveApiBase()) throw new Error('会话所属服务已切换，未发送草稿。')
          if (!revision) return
          try { revision = await send(JSON.parse(submitted) as Draft, revision) }
          catch (error) {
            if (error instanceof ApiHttpError && error.status === 409) {
              const remote = await readSessionDraft(target, sessionId, base)
              if (remote.revision !== revision && submitted === snapshot.value) {
                accept(remote, true)
                cache()
              } else if (remote.revision !== revision) {
                // Only the submitted revision was consumed, not the edit made during the request.
                accept(remote, false)
                cache()
              }
            }
            throw error
          }
          cleared = submitted === snapshot.value
          accept({ revision, draft: { text: '', attachments: [], skills: [] } }, cleared)
          problem.value = ''
          cache()
        })
        return cleared
      } finally {
        sending.value = false
        releaseWhenUnused()
      }
    },
  }
}

const openDrafts = new Map<string, ReturnType<typeof createDraft>>()

export function useNodeSessionDraft(target: SessionTarget, sessionId: string, report: (message: string) => void) {
  const base = getActiveApiBase()
  const device = isRemoteBoard() ? window.location.pathname : base
  const key = `agentpark:node-session-draft:${JSON.stringify([device, target.graphId, target.nodeId, sessionId])}`
  let draft = openDrafts.get(key)
  if (!draft) {
    draft = createDraft(target, sessionId, key, base, report)
    openDrafts.set(key, draft)
  }
  onScopeDispose(draft.retain())
  return draft
}

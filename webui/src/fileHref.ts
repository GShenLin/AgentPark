import { getActiveApiBase, type FileReadContext } from './api'
import { localFileLinkFromHref, type LocalFileLink } from './components/memoryFileLinks'

/** URLs for bytes/downloads share the same workspace contract as text previews. */
export function fileHref(uri: string, context?: FileReadContext | null, download = false) {
  const raw = uri.trim()
  if (!raw || raw.startsWith('#') || raw.startsWith('//')) return raw
  if (raw.startsWith('/api/') && !/^\/api\/files\/raw(?:\?|$)/.test(raw)) return raw
  // Filesystem resource paths preserve literal #, ?, %, and source-like suffixes.
  const isUrl = /^(?:[A-Za-z][A-Za-z0-9+.-]*:)/.test(raw) && !/^[A-Za-z]:[\\/]/.test(raw)
  const reference: Pick<LocalFileLink, 'path' | 'location'> | null = isUrl || raw.startsWith('/api/files/raw?') ? localFileLinkFromHref(raw) : { path: raw }
  if (!reference) return raw
  const query = new URLSearchParams({ path: reference.path })
  if (context) {
    query.set('node_id', context.nodeId)
    query.set('graph_id', context.graphId)
  }
  if (download) query.set('download', 'true')
  const location = !download && reference.location
  const fragment = location ? `#L${location.line}${location.endLine ? `-L${location.endLine}` : ''}` : ''
  return `${getActiveApiBase()}/api/files/raw?${query}${fragment}`
}

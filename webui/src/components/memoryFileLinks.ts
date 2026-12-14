import { getActiveApiBase, type MessageEnvelope } from '../api'
import { extractResponseMetadataInsights } from '../utils/responseMetadataInsights'
import type { ParsedFilePatch } from '../utils/responseMetadataDiff'
import { isResponseMetadataPart, messageParts, responseMetadataPartData } from './memoryFeedTools'

export type LocalFileLink = {
  path: string
  href: string
  location?: SourceLocation
}

/** 源码引用中的 1-based 行号，范围包含结束行。 */
export type SourceLocation = { line: number; endLine?: number }

const lineFragment = /^#L(\d+)(?:C\d+)?(?:-L(\d+)(?:C\d+)?)?$/i
const lineSuffix = /:(\d+)(?::\d+)?$/

function safeDecode(value: string) {
  try {
    return decodeURIComponent(value)
  } catch {
    return value
  }
}

function sourceLocation(start: string | undefined, end?: string): SourceLocation | undefined {
  const line = Number(start)
  const endLine = end === undefined ? line : Number(end)
  if (!Number.isSafeInteger(line) || line < 1 || !Number.isSafeInteger(endLine) || endLine < line) return undefined
  return endLine === line ? { line } : { line, endLine }
}

function fragmentLocation(hash: string) {
  const match = hash.match(lineFragment)
  return sourceLocation(match?.[1], match?.[2])
}

function pathReference(path: string, hash: string) {
  const suffix = path.match(lineSuffix)
  return {
    path: safeDecode(suffix ? path.slice(0, suffix.index) : path).replace(/^\/(?=[A-Za-z]:\/)/, ''),
    location: fragmentLocation(hash) || sourceLocation(suffix?.[1]),
  }
}

export function localFileLinkFromAnchor(anchor: HTMLAnchorElement): LocalFileLink | null {
  if (anchor.hasAttribute?.('download')) return null
  return localFileLinkFromHref(String(anchor.getAttribute('href') || ''))
}

export function localFileLinkFromHref(value: string): LocalFileLink | null {
  let href = value.trim()
  if (!href || href.startsWith('#')) return null
  if (href.startsWith('//')) return null
  if (/^https?:/i.test(href)) {
    let url: URL
    try { url = new URL(href) } catch { return null }
    const apiOrigin = new URL(getActiveApiBase() || window.location.origin, window.location.origin).origin
    if (url.origin !== window.location.origin && url.origin !== apiOrigin) return null
    if (url.pathname === '/api/files/raw' || url.pathname.startsWith('/memories/')) href = url.pathname + url.search + url.hash
    else if (!url.search && /\.[^/]+$/.test(url.pathname) && !url.pathname.startsWith('/api/')) {
      // Browsers expand a conversation's relative file link against the UI origin.
      href = url.pathname.slice(1) + url.hash
    } else return null
  }
  if (/^(mailto|tel|data|blob|javascript):/i.test(href)) return null

  if (/^file:/i.test(href)) {
    try {
      const url = new URL(href)
      const reference = pathReference(url.pathname, url.hash)
      if (url.hostname) reference.path = `//${url.hostname}${reference.path}`
      return reference.path ? { ...reference, href } : null
    } catch {
      return null
    }
  }

  if (/^\/api\/files\/raw(?:\?|$)/.test(href)) {
    try {
      const url = new URL(href, window.location.origin)
      if (url.searchParams.get('download') === 'true' || url.searchParams.get('download') === '1') return null
      const path = String(url.searchParams.get('path') || '').trim()
      return path ? { path, href, location: fragmentLocation(url.hash) } : null
    } catch {
      return null
    }
  }

  if (href.startsWith('/api/')) return null

  const hashIndex = href.indexOf('#')
  const rawPath = href.split(/[?#]/, 1)[0] || ''
  // `example.cpp:12` 是同目录源码引用，不是 URL 协议。
  if (/^[A-Za-z][A-Za-z0-9+.-]*:/.test(href) && !/^[A-Za-z]:[\\/]/.test(href) && !/^[^:]+\.[^:]+:\d+(?::\d+)?$/.test(rawPath)) return null
  const reference = pathReference(rawPath, hashIndex < 0 ? '' : href.slice(hashIndex))
  return reference.path ? { ...reference, href } : null
}

export function documentFilePath(path: string, document: string) {
  if (/^(?:[A-Za-z]:[\\/]|\/|\\\\)/.test(path)) return path
  return document.replace(/[^\\/]+$/, '') + path
}

function normalizedPath(value: string) {
  return safeDecode(String(value || '').trim())
    .replace(/\\/g, '/')
    .replace(/^\.\//, '')
    .replace(/\/{2,}/g, '/')
    .replace(/\/$/, '')
    .toLowerCase()
}

function basename(value: string) {
  const normalized = normalizedPath(value)
  return normalized.slice(normalized.lastIndexOf('/') + 1)
}

export function collectMessageFilePatches(message: MessageEnvelope): ParsedFilePatch[] {
  const output: ParsedFilePatch[] = []
  const seen = new Set<string>()
  for (const part of messageParts(message)) {
    if (!isResponseMetadataPart(part)) continue
    const data = responseMetadataPartData(part) || {}
    const metadata = data.response_metadata && typeof data.response_metadata === 'object'
      ? data.response_metadata
      : data
    const insights = extractResponseMetadataInsights(metadata)
    for (const change of Array.isArray(insights.file_changes) ? insights.file_changes : []) {
      for (const patch of Array.isArray(change.patches) ? change.patches as ParsedFilePatch[] : []) {
        const key = `${patch.operation}\u0000${normalizedPath(patch.path)}\u0000${patch.rawPatch}`
        if (seen.has(key)) continue
        seen.add(key)
        output.push(patch)
      }
    }
  }
  return output
}

export function matchingFilePatches(path: string, patches: ParsedFilePatch[]) {
  const target = normalizedPath(path)
  if (!target) return []

  const pathMatches = patches.filter((patch) => {
    const candidate = normalizedPath(patch.path)
    return candidate === target
      || target.endsWith(`/${candidate}`)
      || candidate.endsWith(`/${target}`)
  })
  if (pathMatches.length) return pathMatches

  const targetBasename = basename(target)
  const basenameMatches = patches.filter((patch) => basename(patch.path) === targetBasename)
  return basenameMatches.length === 1 ? basenameMatches : []
}

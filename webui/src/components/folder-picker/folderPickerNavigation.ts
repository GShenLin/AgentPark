import type { FileItem } from '../../api'

const WINDOWS_DRIVE_ROOT_RE = /^[A-Za-z]:[\\/]?$/
const WINDOWS_UNC_SHARE_ROOT_RE = /^\\\\[^\\/]+[\\/][^\\/]+[\\/]?$/

export function normalizeRootKey(value: string): string {
  const trimmed = String(value || '').trim()
  if (!trimmed) return ''
  if (WINDOWS_DRIVE_ROOT_RE.test(trimmed)) return `${trimmed.slice(0, 1).toUpperCase()}:\\`
  if (trimmed === '/' || trimmed === '\\') return '/'
  return trimmed.replace(/[\\/]+$/, '')
}

export function getParentDirectory(value: string): string {
  const current = String(value || '').trim()
  if (!current) return ''

  if (WINDOWS_DRIVE_ROOT_RE.test(current)) return ''
  if (current === '/' || current === '\\') return ''

  const withoutTrailingSeparator = current.replace(/[\\/]+$/, '')
  if (withoutTrailingSeparator.startsWith('\\\\')) {
    const uncParts = withoutTrailingSeparator.slice(2).split(/[\\/]+/).filter(Boolean)
    if (uncParts.length <= 2) return ''
  }

  const lastSeparator = Math.max(
    withoutTrailingSeparator.lastIndexOf('/'),
    withoutTrailingSeparator.lastIndexOf('\\'),
  )
  if (lastSeparator < 0) return ''
  if (lastSeparator === 0) return withoutTrailingSeparator.slice(0, 1)

  const parent = withoutTrailingSeparator.slice(0, lastSeparator)
  return /^[A-Za-z]:$/.test(parent) ? `${parent}\\` : parent
}

export function canNavigateUpToRoots(
  currentPath: string,
  hasParentDirectory: boolean,
  showingRoots: boolean,
  roots: readonly FileItem[],
): boolean {
  if (showingRoots || hasParentDirectory) return false
  const current = String(currentPath || '').trim()
  if (!current || roots.length === 0) return false
  if (roots.length > 1) return true
  if (WINDOWS_DRIVE_ROOT_RE.test(current) || WINDOWS_UNC_SHARE_ROOT_RE.test(current)) return true
  const currentKey = normalizeRootKey(current)
  return roots.some((root) => normalizeRootKey(root.path) !== currentKey)
}

export function shouldShowRootShortcuts(
  currentPath: string,
  showingRoots: boolean,
  roots: readonly FileItem[],
): boolean {
  const [firstRoot] = roots
  if (showingRoots || !firstRoot) return false
  if (roots.length > 1) return true
  const currentKey = normalizeRootKey(currentPath)
  return normalizeRootKey(firstRoot.path) !== currentKey
}

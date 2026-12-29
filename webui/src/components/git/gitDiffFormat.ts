import type { DiffHunk, DiffRow } from '../../utils/responseMetadataDiff'

const EXTENSION_LANGUAGE_MAP: Record<string, string> = {
  ts: 'ts',
  mts: 'ts',
  cts: 'ts',
  tsx: 'tsx',
  js: 'js',
  mjs: 'js',
  cjs: 'js',
  jsx: 'jsx',
  vue: 'vue',
  py: 'python',
  pyi: 'python',
  cpp: 'cpp',
  cc: 'cpp',
  cxx: 'cpp',
  hpp: 'cpp',
  hh: 'cpp',
  hxx: 'cpp',
  h: 'cpp',
  inl: 'cpp',
  c: 'c',
  cs: 'csharp',
  rs: 'rust',
  go: 'go',
  java: 'java',
  kt: 'kotlin',
  kts: 'kotlin',
  swift: 'swift',
  rb: 'ruby',
  php: 'php',
  json: 'json',
  jsonc: 'json',
  yaml: 'yaml',
  yml: 'yaml',
  toml: 'toml',
  xml: 'xml',
  html: 'html',
  htm: 'html',
  css: 'css',
  scss: 'scss',
  less: 'less',
  md: 'markdown',
  markdown: 'markdown',
  sh: 'bash',
  bash: 'bash',
  zsh: 'bash',
  ps1: 'powershell',
  psm1: 'powershell',
  bat: 'batch',
  cmd: 'batch',
  sql: 'sql',
  ini: 'ini',
  cfg: 'ini',
  cmake: 'cmake',
  lua: 'lua',
}

export function inferCodeLanguageFromPath(filePath: string): string {
  const normalized = filePath.trim().replace(/\\/g, '/')
  const fileName = normalized.slice(normalized.lastIndexOf('/') + 1).toLowerCase()
  if (!fileName) return ''
  if (fileName === 'dockerfile') return 'dockerfile'
  if (fileName === 'cmakelists.txt') return 'cmake'
  const dotIndex = fileName.lastIndexOf('.')
  if (dotIndex < 0 || dotIndex === fileName.length - 1) return ''
  const ext = fileName.slice(dotIndex + 1)
  return EXTENSION_LANGUAGE_MAP[ext] ?? ''
}

export function formatLineRangeLabel(lineNumbers: number[], prefix = ''): string {
  const valid = lineNumbers.filter(num => Number.isFinite(num) && num > 0)
  if (!valid.length) return ''
  const min = Math.min(...valid)
  const max = Math.max(...valid)
  return min === max ? `${prefix}L${min}` : `${prefix}L${min}-L${max}`
}

function hasInlineEdit(lineEdits: Record<number, string> | undefined, lineNumber: number | undefined): boolean {
  return lineNumber !== undefined && lineEdits != null && Object.prototype.hasOwnProperty.call(lineEdits, lineNumber)
}

export function isModifiedDiffRow(row: DiffRow, lineEdits?: Record<number, string>): boolean {
  if (row.before?.kind === 'removed') return true
  if (row.after?.kind === 'added') return true
  return hasInlineEdit(lineEdits, row.after?.lineNumber)
}

export function extractModifiedBlockRows(
  hunk: DiffHunk,
  rowIndex: number,
  lineEdits?: Record<number, string>,
): DiffRow[] {
  const targetRow = hunk.rows[rowIndex]
  if (!targetRow || !isModifiedDiffRow(targetRow, lineEdits)) {
    return hunk.rows
  }
  let start = rowIndex
  let end = rowIndex
  while (start > 0 && isModifiedDiffRow(hunk.rows[start - 1]!, lineEdits)) {
    start -= 1
  }
  while (end < hunk.rows.length - 1 && isModifiedDiffRow(hunk.rows[end + 1]!, lineEdits)) {
    end += 1
  }
  return hunk.rows.slice(start, end + 1)
}

export function formatDiffRowsAsUnified(
  rows: DiffRow[],
  lineEdits?: Record<number, string>,
): { text: string; lineLabel: string } {
  const output: string[] = []
  let pendingRemoved: string[] = []
  let pendingAdded: string[] = []
  const afterLines: number[] = []
  const beforeLines: number[] = []

  const flushPending = () => {
    if (pendingRemoved.length) {
      output.push(...pendingRemoved)
      pendingRemoved = []
    }
    if (pendingAdded.length) {
      output.push(...pendingAdded)
      pendingAdded = []
    }
  }

  for (const row of rows) {
    const edited = hasInlineEdit(lineEdits, row.after?.lineNumber)
    if (!isModifiedDiffRow(row, lineEdits)) {
      flushPending()
      const text = row.after?.text ?? row.before?.text ?? ''
      output.push(` ${text}`)
      if (row.after?.lineNumber !== undefined) afterLines.push(row.after.lineNumber)
      if (row.before?.lineNumber !== undefined) beforeLines.push(row.before.lineNumber)
      continue
    }

    if (row.before?.kind === 'removed') {
      pendingRemoved.push(`-${row.before.text}`)
      if (row.before.lineNumber !== undefined) beforeLines.push(row.before.lineNumber)
    } else if (edited && row.after?.lineNumber !== undefined) {
      const original = row.before?.text ?? row.after.text
      pendingRemoved.push(`-${original}`)
      if (row.before?.lineNumber !== undefined) beforeLines.push(row.before.lineNumber)
    }

    if (row.after?.kind === 'added') {
      const text = edited && row.after.lineNumber !== undefined ? lineEdits![row.after.lineNumber]! : row.after.text
      pendingAdded.push(`+${text}`)
      if (row.after.lineNumber !== undefined) afterLines.push(row.after.lineNumber)
    } else if (edited && row.after?.lineNumber !== undefined) {
      pendingAdded.push(`+${lineEdits![row.after.lineNumber]!}`)
      afterLines.push(row.after.lineNumber)
    }
  }
  flushPending()

  const lineLabel = afterLines.length
    ? formatLineRangeLabel(afterLines)
    : formatLineRangeLabel(beforeLines, 'before ')

  return {
    text: output.join('\n'),
    lineLabel,
  }
}

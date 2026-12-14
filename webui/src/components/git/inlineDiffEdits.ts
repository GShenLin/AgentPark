export function applyLineEdits(originalContent: string, lineEdits: Record<number, string>): string {
  const normalized = originalContent.replace(/\r\n/g, '\n')
  const hasTrailingNewline = normalized.endsWith('\n')
  const rawLines = hasTrailingNewline ? normalized.slice(0, -1).split('\n') : normalized.split('\n')

  const nextLines = rawLines.map((line, index) => {
    const lineNumber = index + 1
    return Object.prototype.hasOwnProperty.call(lineEdits, lineNumber) ? lineEdits[lineNumber]! : line
  })

  const joined = nextLines.join('\n')
  return hasTrailingNewline ? `${joined}\n` : joined
}

export function getOriginalLineText(originalContent: string, lineNumber: number): string | undefined {
  if (lineNumber < 1) return undefined
  const normalized = originalContent.replace(/\r\n/g, '\n')
  const hasTrailingNewline = normalized.endsWith('\n')
  const rawLines = hasTrailingNewline ? normalized.slice(0, -1).split('\n') : normalized.split('\n')
  return rawLines[lineNumber - 1]
}

export function pruneUnchangedLineEdits(
  originalContent: string,
  lineEdits: Record<number, string>,
): Record<number, string> {
  const next: Record<number, string> = {}
  for (const [key, value] of Object.entries(lineEdits)) {
    const lineNumber = Number(key)
    const original = getOriginalLineText(originalContent, lineNumber)
    if (original === undefined || value !== original) {
      next[lineNumber] = value
    }
  }
  return next
}

export function stepFileListIndex(currentIndex: number, total: number, delta: -1 | 1): number {
  if (total <= 0) return -1
  if (currentIndex < 0) return delta > 0 ? 0 : total - 1
  return Math.max(0, Math.min(total - 1, currentIndex + delta))
}

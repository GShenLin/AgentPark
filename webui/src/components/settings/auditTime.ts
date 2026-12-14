/** Render API audit instants in the browser's local timezone. */
export function formatAuditTime(value: string): string {
  if (!value) return '—'
  const date = new Date(value)
  const pad = (part: number, width = 2) => String(part).padStart(width, '0')
  const day = `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
  const clock = `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
  return `${day} ${clock}.${pad(date.getMilliseconds(), 3)}`
}

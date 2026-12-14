const timestampPattern = /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:\d{2})?$/

export function memoryMessageTime(value: string | undefined, includeDate = false): string {
  if (!value) return ''
  const timestamp = timestampPattern.exec(value)
  if (!timestamp) return value
  const [, date, clock, offset] = timestamp
  const time = offset ? `${clock} ${offset}` : clock!
  return includeDate ? `${date!.slice(5)} ${time}` : time
}

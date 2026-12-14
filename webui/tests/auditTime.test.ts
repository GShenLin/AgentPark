import { expect, it } from 'vitest'
import { formatAuditTime } from '../src/components/settings/auditTime'

it('renders equivalent instants consistently without exposing the offset as a clock', () => {
  const localOffset = formatAuditTime('2026-12-02T10:03:05.182078+08:00')
  expect(localOffset).toBe(formatAuditTime('2026-12-02T02:03:05.182078Z'))
  expect(localOffset).toBe(formatAuditTime('2026-12-01T21:03:05.182078-05:00'))
  expect(localOffset).toMatch(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.182$/)
  expect(localOffset).not.toContain('+08:00')
})

it('keeps missing timestamps visibly unknown', () => {
  expect(formatAuditTime('')).toBe('—')
})

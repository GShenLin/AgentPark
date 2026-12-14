import { describe, expect, it } from 'vitest'
import { changedCronTiming, cronTimingDraft, localDateTime } from '../src/components/agent-board/cronScheduleEditor'

describe('node schedule timing editor', () => {
  it('stores a browser-local date as an absolute timestamp', () => {
    const date = new Date(2030, 5, 13, 14, 30)
    const timing = { ...cronTimingDraft(), localAt: localDateTime(date) }
    expect(changedCronTiming(timing, undefined, 0)).toEqual({ kind: 'at', at: date.toISOString() })
    expect(() => changedCronTiming(timing, undefined, date.getTime())).toThrow('nodeCron.invalidDate')
    expect(() => changedCronTiming({ ...timing, localAt: '2030-02-30T09:00' }, undefined, 0)).toThrow('nodeCron.invalidDate')
  })

  it('distinguishes one-shot and recurring intervals and validates the minimum', () => {
    const timing = { ...cronTimingDraft(), kind: 'every', amount: '2', unit: 'hours' } as const
    expect(changedCronTiming(timing)).toEqual({ kind: 'every', seconds: 7200, repeat: false })
    expect(changedCronTiming({ ...timing, repeat: true })).toEqual({ kind: 'every', seconds: 7200, repeat: true })
    expect(() => changedCronTiming({ ...timing, amount: '59', unit: 'seconds' })).toThrow('nodeCron.invalidInterval')
  })

  it('maps a daily clock time to the existing timezone-aware schedule contract', () => {
    const timing = { ...cronTimingDraft(undefined, 'daily'), dailyTime: '11:40', timezone: 'Asia/Shanghai' }
    const daily = { kind: 'cron', expression: '40 11 * * *', timezone: 'Asia/Shanghai' } as const
    expect(changedCronTiming(timing)).toEqual(daily)
    expect(cronTimingDraft(daily)).toMatchObject({ kind: 'daily', dailyTime: '11:40', timezone: 'Asia/Shanghai' })
    expect(changedCronTiming(cronTimingDraft(daily), daily)).toBeUndefined()
    expect(() => changedCronTiming({ ...timing, dailyTime: '24:00' })).toThrow('nodeCron.invalidTime')
  })

  it('does not reset the next run while editing only task content', () => {
    const absolute = { kind: 'at', at: '2020-04-01T01:00:50Z' } as const
    const interval = { kind: 'every', seconds: 86400, repeat: true } as const
    const cron = { kind: 'cron', expression: '0 * * * *', timezone: 'UTC' } as const
    for (const schedule of [absolute, interval, cron]) expect(changedCronTiming(cronTimingDraft(schedule), schedule)).toBeUndefined()
    expect(changedCronTiming({ ...cronTimingDraft(interval), amount: '24', unit: 'hours' }, interval)).toBeUndefined()
  })
})

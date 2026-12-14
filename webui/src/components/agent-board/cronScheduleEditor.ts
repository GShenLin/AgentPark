import type { CronSchedule } from '../../nodeCronApi'

type IntervalUnit = 'seconds' | 'minutes' | 'hours' | 'days'
const intervalMultipliers: Record<IntervalUnit, number> = { seconds: 1, minutes: 60, hours: 3600, days: 86400 }
export const intervalUnits = Object.keys(intervalMultipliers) as IntervalUnit[]

export type CronTimingDraft = {
  kind: CronSchedule['kind'] | 'daily'
  localAt: string
  dailyTime: string
  timezone: string
  amount: string
  unit: IntervalUnit
  repeat: boolean
}

export function localDateTime(date: Date): string {
  const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000)
  return local.toISOString().slice(0, 16)
}

export function cronTimingDraft(schedule?: CronSchedule, defaultKind: 'at' | 'daily' = 'at'): CronTimingDraft {
  const draft: CronTimingDraft = {
    kind: schedule?.kind ?? defaultKind, localAt: '', dailyTime: '',
    timezone: schedule?.kind === 'cron' ? schedule.timezone : Intl.DateTimeFormat().resolvedOptions().timeZone,
    amount: '30', unit: 'minutes', repeat: false,
  }
  if (schedule?.kind === 'at') draft.localAt = localDateTime(new Date(schedule.at))
  if (schedule?.kind === 'every') {
    const unit = [...intervalUnits].reverse().find(item => schedule.seconds % intervalMultipliers[item] === 0)!
    draft.unit = unit
    draft.amount = String(schedule.seconds / intervalMultipliers[unit])
    draft.repeat = schedule.repeat
  }
  if (schedule?.kind === 'cron') {
    const daily = /^(\d{1,2}) (\d{1,2}) \* \* \*$/.exec(schedule.expression)
    if (daily && Number(daily[1]) <= 59 && Number(daily[2]) <= 23) {
      draft.kind = 'daily'
      draft.dailyTime = `${daily[2]!.padStart(2, '0')}:${daily[1]!.padStart(2, '0')}`
    }
  }
  return draft
}

export function changedCronTiming(draft: CronTimingDraft, previous?: CronSchedule, now = Date.now()): CronSchedule | undefined {
  if (draft.kind === 'cron') {
    if (previous?.kind === 'cron') return undefined
    throw new Error('nodeCron.invalidDate')
  }
  if (draft.kind === 'daily') {
    const clock = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(draft.dailyTime)
    if (!clock) throw new Error('nodeCron.invalidTime')
    const expression = `${Number(clock[2])} ${Number(clock[1])} * * *`
    if (previous?.kind === 'cron' && previous.timezone === draft.timezone && cronTimingDraft(previous).dailyTime === draft.dailyTime) {
      return undefined
    }
    return { kind: 'cron', expression, timezone: draft.timezone }
  }
  if (draft.kind === 'at') {
    if (previous?.kind === 'at' && draft.localAt === cronTimingDraft(previous).localAt) return undefined
    const date = new Date(draft.localAt)
    if (!Number.isFinite(date.getTime()) || localDateTime(date) !== draft.localAt || date.getTime() <= now) {
      throw new Error('nodeCron.invalidDate')
    }
    return { kind: 'at', at: date.toISOString() }
  }
  const amount = Number(draft.amount)
  const seconds = amount * intervalMultipliers[draft.unit]
  if (!Number.isInteger(amount) || seconds < 60 || seconds > 31536000) throw new Error('nodeCron.invalidInterval')
  if (previous?.kind === 'every' && previous.seconds === seconds && previous.repeat === draft.repeat) return undefined
  return { kind: 'every', seconds, repeat: draft.repeat }
}

export type ConnectionStage = 'cloud' | 'device' | 'transport' | 'connected'
export interface ConnectionProgress { stage: ConnectionStage; elapsedMs: number; stageMs: number }
export const connectionStages: Record<ConnectionStage, string> = {
  cloud: '正在连接云端并验证身份…', device: '云端已连接，正在等待设备回应…',
  transport: '设备已回应，正在建立加密数据通道…', connected: '数据通道已连接',
}
const budgets: Record<ConnectionStage, number> = { cloud: 10000, device: 20000, transport: 20000, connected: 0 }

/** Finite phase budgets plus an overall deadline; duplicate events never extend it. */
export class ConnectionTimeline {
  private started = performance.now()
  private since = this.started
  private stage: ConnectionStage | undefined
  private timer: ReturnType<typeof setTimeout> | undefined
  private closed = false
  readonly events: ConnectionProgress[] = []
  private report: (progress: ConnectionProgress) => void
  private fail: (error: Error) => void
  constructor(report: (progress: ConnectionProgress) => void, fail: (error: Error) => void) {
    this.report = report; this.fail = fail
  }
  enter(stage: ConnectionStage) {
    if (this.closed || this.stage === stage) return
    clearTimeout(this.timer)
    const now = performance.now()
    const progress = { stage, elapsedMs: Math.round(now - this.started), stageMs: Math.round(now - this.since) }
    this.stage = stage; this.since = now; this.events.push(progress); this.report(progress)
    if (stage !== 'connected') {
      this.timer = setTimeout(() => this.fail(new Error(`${connectionStages[stage].replace('…', '')}超时，请检查网络或设备状态。`)),
        Math.max(0, Math.min(budgets[stage], 40000 - progress.elapsedMs)))
    }
  }
  close() { this.closed = true; clearTimeout(this.timer) }
}

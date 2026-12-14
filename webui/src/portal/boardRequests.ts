import { combineAbortSignals } from '../utils/combineAbortSignals'

let generation = 0
let available = false
let reads = new AbortController()

export class BoardUnavailableError extends Error {
  constructor() { super('设备连接已断开，正在后台重连；本次操作尚未提交，请恢复连接后重试。') }
}

export class BoardRequestInterruptedError extends Error {
  readonly isRead: boolean
  constructor(isRead: boolean) {
    super(isRead ? '旧连接的读取已取消。' : '连接已中断，操作结果待确认；不会自动重复提交。')
    this.isRead = isRead
  }
}

export function suspendBoardRequests() {
  available = false
  generation += 1
  reads.abort()
  reads = new AbortController()
}

export function resumeBoardRequests() { available = true }

export function captureBoardRequest(init?: RequestInit) {
  if (!available) throw new BoardUnavailableError()
  const current = generation
  const isRead = ['GET', 'HEAD'].includes((init?.method || 'GET').toUpperCase())
  const combined = isRead && init?.signal ? combineAbortSignals(init.signal, reads.signal) : null
  return {
    signal: isRead ? combined?.signal ?? reads.signal : init?.signal,
    dispose() { combined?.dispose() },
    check() {
      if (current !== generation || !available) {
        // Never classify interrupted writes as retryable network errors.
        throw new BoardRequestInterruptedError(isRead)
      }
    },
  }
}

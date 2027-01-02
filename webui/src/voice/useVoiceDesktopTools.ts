import { onScopeDispose, ref, watch, type Ref } from 'vue'
import { voiceRequest, type VoiceTarget } from '../voiceApi'
import type { AnnotationDrawing } from './screenAnnotations'
import type { ScreenImageDelivery } from './RealtimeDialogue'
import { voiceDelay } from './voiceRetry'

type DesktopSession = { target: VoiceTarget; session: string }

export type VoiceDesktopOperationSnapshot = {
  operation_id: string
  goal: string
  status: string
  summary: string
  steps_executed: number
  llm_turns: number
  interrupt_reason?: string | null
  confirmation_reason?: string | null
  trace: string[]
}

export type VoiceDesktopController = {
  operate: (goal: string, windowHint: string) => Promise<string>
  steer: (instruction: string) => Promise<string>
  stop: () => Promise<string>
  pollStatus: () => Promise<{ watching: boolean; pushed_frames: number; operation: VoiceDesktopOperationSnapshot | null }>
}

/** Server-side transports deliver pixels directly; DataChannel transports forward frames via oai-events. */
export function useVoiceDesktopTools(
  session: () => DesktopSession,
  connected: Ref<boolean>,
  publishScreenImage?: (frame: ScreenImageDelivery) => Promise<void>,
) {
  const drawn = ref(false), watching = ref(false), operating = ref(false), error = ref('')
  let watchPump: AbortController | undefined

  function stopWatchPump() {
    watchPump?.abort()
    watchPump = undefined
  }

  function startWatchPump() {
    stopWatchPump()
    if (!publishScreenImage) return
    const controller = new AbortController()
    watchPump = controller
    const signal = controller.signal
    void (async () => {
      while (!signal.aborted && watching.value && connected.value) {
        try {
          const result = await request('desktop', { action: 'pull_frame' })
          if (signal.aborted) return
          if (!result.watching) {
            watching.value = false
            return
          }
          if (result.frame && typeof result.frame.frame_id === 'string' && typeof result.frame.image_url === 'string') {
            await publishScreenImage(result.frame as ScreenImageDelivery)
            error.value = ''
          }
          await voiceDelay(signal, 400)
        } catch (cause) {
          if (signal.aborted) return
          error.value = `实时看屏发送失败：${cause instanceof Error ? cause.message : String(cause)}`
          try { await voiceDelay(signal, 1500) } catch { return }
        }
      }
    })()
  }

  async function request(path: string, payload?: object, method: 'POST' | 'GET' = 'POST') {
    const owner = session()
    const init: RequestInit = { method, signal: AbortSignal.timeout(45000) }
    if (method === 'POST') init.body = JSON.stringify(payload ?? {})
    const result = await voiceRequest(owner.target, `/${encodeURIComponent(owner.session)}/${path}`, init)
    if (result?.ok !== true) throw new Error('执行设备未确认操作成功。')
    return result
  }
  async function capture(id: string, displayId: string) {
    const result = await request('screenshot', { request_id: id, display_id: displayId })
    if (result.delivery_channel === 'data_channel') {
      const delivery = result.image_delivery as ScreenImageDelivery | undefined
      if (!delivery || typeof delivery.frame_id !== 'string' || !delivery.frame_id || typeof delivery.image_url !== 'string' || !delivery.image_url) {
        throw new Error('截图数据缺少画面内容。')
      }
      if (!publishScreenImage) throw new Error('当前通话未绑定画面数据通道。')
      await publishScreenImage(delivery)
      const { image_delivery: _ignoredImage, delivery_channel: _ignoredChannel, ...receipt } = result
      const confirmed = { ...receipt, delivered: true }
      if (typeof confirmed.frame_id !== 'string' || !confirmed.frame_id
          || typeof confirmed.width !== 'number' || typeof confirmed.height !== 'number') {
        throw new Error('截图未确认送达语音模型。')
      }
      return JSON.stringify(confirmed)
    }
    if (result.delivered !== true || typeof result.frame_id !== 'string' || !result.frame_id
        || typeof result.width !== 'number' || typeof result.height !== 'number') throw new Error('截图未确认送达语音模型。')
    return JSON.stringify(result)
  }
  async function draw(drawing: AnnotationDrawing) {
    await request('annotations', drawing)
    drawn.value = drawing.action !== 'clear'
    error.value = ''
    return drawing.action === 'clear' ? '桌面标注已清除。' : '已在执行设备上绘制标注。'
  }
  async function clear() {
    try { await draw({ action: 'clear', frame_id: '', duration_seconds: 1, shapes: [] }) }
    catch (cause) { error.value = `清除标注失败：${cause instanceof Error ? cause.message : String(cause)}` }
  }
  async function operate(goal: string, windowHint: string) {
    const result = await request('desktop', { action: 'operate', goal, window_hint: windowHint })
    operating.value = true
    error.value = ''
    return JSON.stringify(result)
  }
  async function steer(instruction: string) {
    const result = await request('desktop', { action: 'steer', instruction })
    error.value = ''
    return JSON.stringify(result)
  }
  async function stop() {
    const result = await request('desktop', { action: 'stop' })
    operating.value = false
    error.value = ''
    return JSON.stringify(result)
  }
  async function pollStatus() {
    const result = await request('desktop', undefined, 'GET')
    watching.value = Boolean(result.watching)
    operating.value = result.operation?.status === 'running'
    return {
      watching: Boolean(result.watching),
      pushed_frames: Number(result.pushed_frames || 0),
      operation: (result.operation ?? null) as VoiceDesktopOperationSnapshot | null,
    }
  }
  async function toggleWatch() {
    try {
      const action = watching.value ? 'watch_stop' : 'watch_start'
      const result = await request('desktop', { action, display_id: '' })
      watching.value = Boolean(result.watching)
      error.value = ''
      if (watching.value && result.delivery_channel === 'data_channel') startWatchPump()
      else stopWatchPump()
    } catch (cause) {
      error.value = `切换实时看屏失败：${cause instanceof Error ? cause.message : String(cause)}`
    }
  }
  async function stopNow() {
    try { await stop() }
    catch (cause) { error.value = `停止桌面操控失败：${cause instanceof Error ? cause.message : String(cause)}` }
  }
  const desktopControl: VoiceDesktopController = { operate, steer, stop, pollStatus }
  watch(connected, value => {
    if (!value) {
      stopWatchPump()
      drawn.value = false; watching.value = false; operating.value = false; error.value = ''
    }
  })
  onScopeDispose(stopWatchPump)
  return { capture, draw, clear, toggleWatch, stopNow, desktopControl, drawn, watching, operating, error }
}

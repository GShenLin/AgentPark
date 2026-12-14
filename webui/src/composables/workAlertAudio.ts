import { ref } from 'vue'
import { getActiveApiBase } from '../api'
import { readCompletionSoundMode, shouldPlayCompletionSound } from '../workAlertSettings'

export const audioReady = ref(false)
let audioContext: AudioContext | null = null
let audioCleanup: (() => void) | null = null
const scopeKey = () => `agentpark:completion-audio:${getActiveApiBase()}`
const focusLock = () => `${scopeKey()}:focused`

function getAudioContext() {
  if (!audioContext) audioContext = new window.AudioContext()
  return audioContext
}

export async function enableWorkAlertAudio() {
  if (typeof window === 'undefined' || typeof window.AudioContext === 'undefined') return false
  try {
    const context = getAudioContext()
    if (context.state === 'suspended') await context.resume()
    audioReady.value = context.state === 'running'
    return audioReady.value
  } catch {
    audioReady.value = false
    return false
  }
}

function scheduleTone() {
  const context = getAudioContext()
  const start = context.currentTime
  const gain = context.createGain()
  gain.gain.setValueAtTime(0.0001, start)
  gain.gain.exponentialRampToValueAtTime(0.22, start + 0.02)
  gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.55)
  gain.connect(context.destination)
  for (const [offset, frequency] of [[0, 660], [0.16, 880]] as const) {
    const oscillator = context.createOscillator()
    oscillator.type = 'sine'
    oscillator.frequency.setValueAtTime(frequency, start + offset)
    oscillator.connect(gain)
    oscillator.start(start + offset)
    oscillator.stop(start + offset + 0.28)
  }
}

export async function playWorkAlertTone() {
  if (await enableWorkAlertAudio()) scheduleTone()
}

function documentFocused() {
  return typeof document !== 'undefined' && document.visibilityState === 'visible' && document.hasFocus()
}

async function anyWindowFocused() {
  if (documentFocused()) return true
  if (typeof navigator === 'undefined' || !navigator.locks) return false
  const { held } = await navigator.locks.query()
  return held?.some(lock => lock.name === focusLock()) ?? false
}

export async function playCompletionTone(alertId: string, preference: unknown) {
  const mode = readCompletionSoundMode(preference)
  if (mode === 'mute' || mode === 'unfocused' && documentFocused()) return
  if (!(await enableWorkAlertAudio())) return
  if (!shouldPlayCompletionSound(mode, mode === 'unfocused' && await anyWindowFocused())) return
  if (typeof navigator === 'undefined' || !navigator.locks) {
    // Web Locks requires a secure browser context. Per-page event deduplication
    // still applies on HTTP remote clients that cannot coordinate windows.
    scheduleTone()
    return
  }
  await navigator.locks.request(scopeKey(), () => {
    // A main window and several node windows receive the same completion.
    // Serialize their receipts so a task produces one tone on this device.
    const raw = window.localStorage.getItem(scopeKey())
    const receipts: unknown = raw === null ? [] : JSON.parse(raw)
    if (!Array.isArray(receipts) || !receipts.every(id => typeof id === 'string')) {
      throw new Error('Invalid completion audio receipts')
    }
    if (receipts.includes(alertId)) return
    window.localStorage.setItem(scopeKey(), JSON.stringify([...receipts.slice(-255), alertId]))
    scheduleTone()
  })
}

/** Hold a shared focus lock while this window is in front; crashes release it. */
function trackWindowFocus() {
  if (typeof navigator === 'undefined' || !navigator.locks || typeof document === 'undefined') return () => {}
  let pending: AbortController | null = null
  let release: (() => void) | undefined
  const releaseFocus = () => {
    pending?.abort()
    pending = null
    release?.()
    release = undefined
  }
  const update = () => {
    releaseFocus()
    if (!documentFocused()) return
    const controller = new AbortController()
    pending = controller
    void navigator.locks.request(focusLock(), { mode: 'shared', signal: controller.signal }, () => {
      if (controller.signal.aborted) return
      return new Promise<void>(resolve => { release = resolve })
    }).catch(error => {
      if (error instanceof Error && error.name === 'AbortError') return
      console.error('Failed to report completion audio focus.', error)
    })
  }
  window.addEventListener('focus', update)
  window.addEventListener('blur', update)
  window.addEventListener('pagehide', releaseFocus)
  document.addEventListener('visibilitychange', update)
  update()
  return () => {
    releaseFocus()
    window.removeEventListener('focus', update)
    window.removeEventListener('blur', update)
    window.removeEventListener('pagehide', releaseFocus)
    document.removeEventListener('visibilitychange', update)
  }
}

export function initializeWorkAlertAudio() {
  if (audioCleanup || typeof window === 'undefined') return audioCleanup || (() => undefined)
  const prime = () => { void enableWorkAlertAudio() }
  window.addEventListener('pointerdown', prime, { once: true, passive: true })
  window.addEventListener('keydown', prime, { once: true })
  const stopFocus = trackWindowFocus()
  audioCleanup = () => {
    stopFocus()
    window.removeEventListener('pointerdown', prime)
    window.removeEventListener('keydown', prime)
    audioCleanup = null
  }
  return audioCleanup
}

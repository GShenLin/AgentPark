<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { nextTick, onUnmounted, ref } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import { t } from '../i18n'
import { preferContinuousQrFocus, qrCaptureConstraints } from './qrCamera'

const props = defineProps<{ busy: boolean; help: string }>()
const emit = defineEmits<{ clearError: []; scan: [value: string] }>()
const screen = ref<HTMLDialogElement>()
const camera = ref<HTMLVideoElement>()
const authorizationOpen = ref(false)
const starting = ref(false)
const guideSize = ref(0)
const error = ref('')
const android = /\bAgentParkAndroid\//.test(navigator.userAgent)
let session: AbortController | undefined
let stream: MediaStream | undefined
let frame = 0

function stop() {
  session?.abort()
  session = undefined
  cancelAnimationFrame(frame)
  stream?.getTracks().forEach(track => track.stop())
  stream = undefined
  if (camera.value) camera.value.srcObject = null
  if (screen.value?.open) screen.value.close()
  starting.value = false
  guideSize.value = 0
}

function openCamera() {
  if (props.busy || session) return
  error.value = ''
  emit('clearError')
  if (!navigator.mediaDevices?.getUserMedia) { error.value = t('portal.cameraUnavailable'); return }
  // Android supplies the consent sheet as part of its WebView permission handler.
  if (android) void start()
  else authorizationOpen.value = true
}

async function start() {
  const dialog = screen.value
  const video = camera.value
  if (!dialog || !video || props.busy || session) return
  authorizationOpen.value = false
  const attempt = new AbortController()
  session = attempt
  starting.value = true
  try {
    const captured = await navigator.mediaDevices.getUserMedia({ audio: false, video: qrCaptureConstraints })
    if (attempt.signal.aborted) { captured.getTracks().forEach(track => track.stop()); return }
    stream = captured
    const [track] = captured.getVideoTracks()
    if (track) await preferContinuousQrFocus(track)
    const { default: decode } = await import('jsqr')
    if (attempt.signal.aborted) return
    dialog.showModal()
    video.srcObject = captured
    await nextTick()
    if (attempt.signal.aborted) return
    await video.play()
    if (attempt.signal.aborted) return
    const context = document.createElement('canvas').getContext('2d', { willReadFrequently: true })
    if (!context) throw new Error('Camera image canvas unavailable.')
    starting.value = false
    let lastFrame = -Infinity
    function scan(now: number) {
      if (!context || !video || attempt.signal.aborted) return
      if (now - lastFrame >= 125 && video.videoWidth && video.videoHeight && video.clientWidth && video.clientHeight) {
        lastFrame = now
        const sourceWidth = video.videoWidth
        const sourceHeight = video.videoHeight
        const previewScale = Math.min(video.clientWidth / sourceWidth, video.clientHeight / sourceHeight)
        guideSize.value = Math.floor(Math.min(sourceWidth, sourceHeight) * previewScale * 0.92)
        const scale = Math.min(1, 1280 / Math.max(sourceWidth, sourceHeight))
        const width = Math.max(1, Math.round(sourceWidth * scale))
        const height = Math.max(1, Math.round(sourceHeight * scale))
        if (context.canvas.width !== width || context.canvas.height !== height) {
          context.canvas.width = width
          context.canvas.height = height
        }
        context.drawImage(video, 0, 0, width, height)
        const pixels = context.getImageData(0, 0, width, height)
        const result = decode(pixels.data, width, height, { inversionAttempts: 'dontInvert' })
        if (result) {
          stop()
          emit('scan', result.data)
          return
        }
      }
      frame = requestAnimationFrame(scan)
    }
    frame = requestAnimationFrame(scan)
  } catch (cause) {
    if (attempt.signal.aborted) return
    stop()
    error.value = t(cause instanceof DOMException && cause.name === 'NotAllowedError'
      ? 'portal.cameraDenied' : 'portal.cameraUnavailable')
  }
}

onUnmounted(() => { if (session) stop() })
</script>

<template>
  <section class="code-scanner">
    <p>{{ help }}</p>
    <div class="scan-actions">
      <ActionButton variant="primary" block :disabled="busy || starting" @click="openCamera">{{ t('portal.openCamera') }}</ActionButton>
      <p v-if="starting" role="status">{{ t('portal.cameraStarting') }}</p>
      <p v-if="error" class="scan-error" role="alert">{{ appErrorMessage(error) }}</p>
    </div>
  </section>
  <MobileActionSheet v-if="!android" v-model:open="authorizationOpen" :title="t('portal.cameraConsent')" bottom>
    <p>{{ t('portal.cameraConsentHelp') }}</p>
    <ActionButton variant="primary" block @click="start">{{ t('portal.allowCamera') }}</ActionButton>
    <ActionButton block @click="authorizationOpen = false">{{ t('common.cancel') }}</ActionButton>
  </MobileActionSheet>
  <Teleport to="body">
    <dialog ref="screen" class="camera-dialog" :aria-label="t('pa.scanCode')" @cancel.prevent="stop">
      <header class="camera-toolbar">
        <h2>{{ t('pa.scanCode') }}</h2>
        <ActionButton @click="stop">{{ t('common.cancel') }}</ActionButton>
      </header>
      <div class="camera-stage">
        <video ref="camera" muted autoplay playsinline :aria-label="t('portal.cameraPreview')" />
        <span v-if="guideSize" class="scan-frame" :style="{ width: `${guideSize}px` }" aria-hidden="true" />
      </div>
      <p v-if="starting" class="camera-status" role="status">{{ t('portal.cameraStarting') }}</p>
      <p v-else class="camera-status">{{ t('portal.alignQr') }}</p>
    </dialog>
  </Teleport>
</template>

<style scoped>
.code-scanner { display: flex; flex-direction: column; gap: 14px; }
.scan-actions { display: grid; gap: 8px; margin-block-start: auto; }
p { margin: 0; color: var(--text-secondary); font-size: 14px; line-height: 1.5; }
.camera-dialog {
  position: fixed; inset: 0; width: 100%; height: 100dvh; max-width: none; max-height: none;
  margin: 0; padding: 0; border: 0; overflow: hidden; color: #fff; background: #131617;
}
.camera-dialog::backdrop { background: #131617; }
.camera-dialog[open] { display: grid; grid-template-rows: auto minmax(0, 1fr) auto; }
.camera-stage { position: relative; min-width: 0; min-height: 0; }
video { display: block; width: 100%; height: 100%; object-fit: contain; }
.scan-frame {
  position: absolute; top: 50%; left: 50%; aspect-ratio: 1;
  transform: translate(-50%, -50%); border: 2px solid #fff; border-radius: 18px;
  pointer-events: none;
}
.camera-toolbar {
  display: flex; justify-content: space-between; align-items: center; gap: 14px;
  padding: max(14px, env(safe-area-inset-top)) max(18px, env(safe-area-inset-right)) 14px max(18px, env(safe-area-inset-left));
  background: linear-gradient(#0009, transparent);
}
.camera-toolbar h2 { margin: 0; font-size: 18px; }
.camera-toolbar :deep(button) {
  min-width: 64px; min-height: 44px; border-color: #ffffff52; background: #15191cba; color: #fff;
}
.camera-status {
  padding: 14px 18px max(18px, calc(env(safe-area-inset-bottom) + 12px));
  background: linear-gradient(transparent, #0009); color: #fff; text-align: center;
}
.scan-error { color: var(--ui-danger-text); }
</style>

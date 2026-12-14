import { computed, onMounted, onUnmounted, ref } from 'vue'
import { PHONE_PREVIEW_FRAME_ATTRIBUTE } from '../mobile/phonePreviewLocation'

export type PortalQrMode = 'scan' | 'display'

export function usePortalQrMode(androidApp: boolean, phoneLogin: boolean) {
  const preview = globalThis.window?.frameElement?.hasAttribute(PHONE_PREVIEW_FRAME_ATTRIBUTE)
  const viewport = globalThis.window?.matchMedia?.('(max-width: 760px)')
  const narrow = ref(viewport?.matches ?? false)
  const onChange = (event: MediaQueryListEvent) => { narrow.value = event.matches }
  onMounted(() => viewport?.addEventListener('change', onChange))
  onUnmounted(() => viewport?.removeEventListener('change', onChange))
  return computed<PortalQrMode>(() => androidApp || phoneLogin || preview || narrow.value ? 'scan' : 'display')
}

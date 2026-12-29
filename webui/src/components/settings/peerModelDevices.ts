import { reactive } from 'vue'
import { getActiveApiBase, requestApiJson } from '../../api'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'

interface ModelDevice {
  id: string
  name: string
  connected: boolean
  baseUrl: string
}

export function peerModelId(url: string): string {
  return /^http:\/\/127\.0\.0\.1:\d+\/api\/peer-model\/([0-9a-f]{64})\/v1\/?$/.exec(url)?.[1] ?? ''
}

export function usePeerModelDevices() {
  const state = reactive({
    devices: [] as ModelDevice[],
    loading: false,
    pending: false,
    error: '',
  })

  async function refresh() {
    if (state.loading) return
    state.loading = true
    state.error = ''
    try {
      const result: { devices: ModelDevice[]; pending: boolean } =
        await requestApiJson(getActiveApiBase(), '/api/peer-model/devices')
      state.devices = result.devices.sort((a, b) => Number(b.connected) - Number(a.connected)
        || a.name.localeCompare(b.name) || a.id.localeCompare(b.id))
      state.pending = result.pending
    } catch (error) {
      state.devices = []
      state.error = appErrorMessage(String((error as Error).message || error))
    } finally {
      state.loading = false
    }
  }

  function label(device: ModelDevice) {
    const duplicate = state.devices.some(item => item.name === device.name && item.id !== device.id)
    const name = duplicate ? device.name + ' · ' + device.id.slice(0, 8) : device.name
    return name + ' · ' + t(device.connected ? 'provider.peerConnected' : 'provider.peerDisconnected')
  }

  function describe(url: string) {
    const id = peerModelId(url)
    if (!id) return url
    const row = state.devices.find(item => item.id === id)
    if (row) return label(row)
    return t(state.loading || state.pending ? 'provider.peerDevices' : 'provider.peerUnavailable')
      + ' · ' + id.slice(0, 8)
  }

  return { state, refresh, label, describe }
}

export type PeerModelDirectory = ReturnType<typeof usePeerModelDevices>

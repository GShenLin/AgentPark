// @vitest-environment happy-dom
import { createApp } from 'vue'
import { expect, it, vi } from 'vitest'
import PeerNetworkPanel from '../src/components/settings/PeerNetworkPanel.vue'
import { peerApi, type PeerStatus } from '../src/peerNetworkApi'

vi.mock('../src/peerNetworkApi', async importOriginal => ({
  ...await importOriginal<typeof import('../src/peerNetworkApi')>(), peerApi: vi.fn(),
}))
vi.mock('../src/components/device-chat/useLocalDeviceAvatar', () => ({
  useLocalDeviceAvatar: () => ({ loading: false, error: '', load: vi.fn() }),
}))
vi.mock('../src/components/settings/RemoteWorkersPanel.vue', () => ({ default: { render: () => null } }))

const freshStatus: PeerStatus = {
  settings: { enabled: false, server_ip: '', display_name: 'Workstation' },
  peers: [], peer_id: 'self', enrollment_state: 'disconnected', coordinator_connected: false,
  pairing_ready: false, cloud_pairing: [], lan_pairing: [], portal_board: false, device_name: 'Workstation', error: '',
}

it.each([freshStatus.settings, { ...freshStatus.settings, enabled: true, server_ip: '192.0.2.10' }])(
  'starts blank and loads settings without writing them: $server_ip', async savedSettings => {
    const api = vi.mocked(peerApi)
    api.mockReset().mockResolvedValue({ ...freshStatus, settings: savedSettings })
    const root = document.createElement('div')
    const app = createApp(PeerNetworkPanel)
    app.mount(root)
    try {
      const fieldset = root.querySelector('fieldset')!
      const [, address, cloud] = fieldset.querySelectorAll<HTMLInputElement>('input')
      expect(address?.value).toBe('')
      expect(cloud?.checked).toBe(false)
      expect(fieldset.disabled).toBe(true)
      await vi.waitFor(() => expect(fieldset.disabled).toBe(false))
      expect(address?.value).toBe(savedSettings.server_ip)
      expect(cloud?.checked).toBe(savedSettings.enabled)
      expect(root.querySelector('form fieldset:disabled')).toBeNull()
      expect(api).toHaveBeenCalledExactlyOnceWith()
    } finally { app.unmount() }
  },
)

// @vitest-environment happy-dom
import { createApp, nextTick } from 'vue'
import { expect, it, vi } from 'vitest'
import PeerNetworkPanel from '../src/components/settings/PeerNetworkPanel.vue'
import { t } from '../src/i18n'
import { peerApi, type PeerInfo, type PeerStatus } from '../src/peerNetworkApi'

vi.mock('../src/peerNetworkApi', async importOriginal => ({
  ...await importOriginal<typeof import('../src/peerNetworkApi')>(), peerApi: vi.fn(),
}))
vi.mock('../src/components/device-chat/useLocalDeviceAvatar', () => ({
  useLocalDeviceAvatar: () => ({ loading: false, error: '', load: vi.fn() }),
}))
vi.mock('../src/components/settings/RemoteWorkersPanel.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/desktopEnvironment', () => ({ isLocalDesktop: () => false }))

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
      expect(root.querySelector<HTMLFieldSetElement>('form fieldset')?.disabled).toBe(false)
      expect(api).toHaveBeenCalledExactlyOnceWith()
    } finally { app.unmount() }
  },
)

const lan: PeerInfo = {
  name: 'Laptop', peer_id: 'a'.repeat(64), paired: true, state: 'connected', error: '',
  has_grant: true, graph_ids: [], read_only: false, share_billing: false, lan: { ip: '192.0.2.8', port: 8766 },
}

it('opens the connected device in a separate Board without changing local permissions', async () => {
  const other = { ...lan, lan: null, peer_id: 'b'.repeat(64), name: 'Desktop', has_grant: false }
  const offline = { ...lan, peer_id: 'c'.repeat(64), state: 'disconnected' }
  vi.mocked(peerApi).mockReset().mockResolvedValue({ ...freshStatus, peers: [lan, other, offline] })
  const open = vi.spyOn(window, 'open').mockReturnValue(null)
  const root = document.createElement('div')
  const app = createApp(PeerNetworkPanel)
  app.mount(root)
  try {
    await vi.waitFor(() => expect(root.querySelector('fieldset')?.disabled).toBe(false))
    const buttons = [...root.querySelectorAll('button')].filter(button =>
      button.textContent?.trim() === t('settingsContent.peer.openWorkspace'))
    expect(buttons).toHaveLength(3)
    for (const button of buttons) button.click()
    await nextTick()
    expect(open.mock.calls).toEqual([lan, other].map(peer =>
      [`/peer-board/${peer.peer_id}`, '_blank', expect.stringContaining('popup,noopener')]))
    expect(buttons[2]!.disabled).toBe(true)
    expect(root.querySelector<HTMLDetailsElement>('.peer-sharing')!.open).toBe(false)
    expect(root.querySelector('.workspace')).toBeNull()
    expect(peerApi).toHaveBeenCalledExactlyOnceWith()
    const edit = [...root.querySelectorAll('button')].find(button =>
      button.textContent?.trim() === t('settingsContent.peer.editGrant'))
    edit!.click()
    await nextTick()
    expect(root.querySelector<HTMLInputElement>('.peer-sharing input')!.value).toBe(lan.peer_id)
  } finally { open.mockRestore(); app.unmount() }
})

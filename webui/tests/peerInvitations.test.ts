// @vitest-environment happy-dom
import { createApp, h, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { expect, it, vi } from 'vitest'
import PeerInvitations from '../src/components/settings/PeerInvitations.vue'
import PortalPairing from '../src/portal/PortalPairing.vue'
import { setLocale, useI18n } from '../src/i18n'
import type { PeerStatus } from '../src/peerNetworkApi'

const connectedStatus: PeerStatus = {
  settings: { enabled: true, server_ip: '127.0.0.1', display_name: 'Test' }, peers: [],
  peer_id: 'self', enrollment_state: 'approved', coordinator_connected: true,
  pairing_ready: false, cloud_pairing: [], lan_pairing: [], portal_board: false, device_name: 'Test', error: '',
}

it('offers local approval while the coordinator is offline and distinguishes sent requests', async () => {
  const locale = useI18n().locale.value
  const status: PeerStatus = {
    settings: { enabled: false, server_ip: '', display_name: 'Test' }, peers: [],
    peer_id: 'self', enrollment_state: 'disconnected', coordinator_connected: false,
    pairing_ready: false, cloud_pairing: [], portal_board: false, device_name: 'Test', error: '',
    lan_pairing: [
      { peer_id: 'first', name: 'Incoming device', state: 'incoming', invitation: 'one' },
      { peer_id: 'second', name: 'Outgoing device', state: 'outgoing', invitation: 'two' },
    ],
  }
  try {
    setLocale('zh-CN')
    const html = await renderToString(h(PeerInvitations, { status, busy: false }))
    expect(html).toContain('收到邀请')
    expect(html).toContain('同意')
    expect(html).toContain('拒绝')
    expect(html).toContain('等待对方确认')
    expect(html).toContain('撤回邀请')
    expect(html).toContain('云端互联已关闭')
    expect(html).not.toContain('<form')
  } finally { setLocale(locale) }
})

it('distinguishes a missing invitation directory, a pending directory, and a valid empty list', async () => {
  const locale = useI18n().locale.value
  const legacyStatus = { ...connectedStatus } as Partial<PeerStatus>
  delete legacyStatus.pairing_ready
  delete legacyStatus.cloud_pairing
  delete legacyStatus.lan_pairing
  const render = (status: PeerStatus) => renderToString(h(PeerInvitations, { status, busy: false }))
  try {
    setLocale('zh-CN')
    expect(await render(legacyStatus as PeerStatus)).toContain('请更新并重启该设备的 AgentPark')
    expect(await render(connectedStatus)).toContain('已连接授权服务器，正在等待邀请列表')
    const ready = await render({ ...connectedStatus, pairing_ready: true })
    expect(ready).toContain('对方设备码')
    expect(ready).not.toContain('<select')
  } finally { setLocale(locale) }
})

it('invites an exact device code without loading candidates and rejects incomplete or own codes', async () => {
  const own = 'a'.repeat(64)
  const other = 'b'.repeat(64)
  const onAct = vi.fn()
  const root = document.createElement('div')
  const app = createApp(PeerInvitations, {
    status: { ...connectedStatus, peer_id: own, pairing_ready: true }, busy: false, onAct,
  })
  app.mount(root)
  try {
    const input = root.querySelector('input')!
    const form = root.querySelector('form')!
    const button = form.querySelector('button')!
    for (const value of ['', other.slice(1), 'z'.repeat(64), own, '  ' + other.toUpperCase() + '  ']) {
      input.value = value
      input.dispatchEvent(new Event('input'))
      await nextTick()
      expect(button.disabled).toBe(value.trim().toLowerCase() !== other)
      form.dispatchEvent(new Event('submit', { cancelable: true }))
    }
    expect(onAct.mock.calls).toEqual([['cloud', { action: 'invite', target: other }]])
  } finally { app.unmount() }
})

it('lets an administrator link two distinct full codes without a device selector', async () => {
  const fetch = vi.fn(async () => Response.json({ pairs: [] }))
  vi.stubGlobal('fetch', fetch)
  const root = document.createElement('div')
  const app = createApp(PortalPairing)
  app.mount(root)
  try {
    const [first, second] = root.querySelectorAll('input')
    const typeCode = async (input: HTMLInputElement, value: string) => {
      input.value = value
      input.dispatchEvent(new Event('input'))
      await nextTick()
    }
    expect(root.querySelector('select')).toBeNull()
    await typeCode(first!, 'a'.repeat(64))
    await typeCode(second!, 'a'.repeat(64))
    expect(root.querySelector('button')).toBeNull()
    await typeCode(second!, '  ' + 'B'.repeat(64) + '  ')
    await vi.waitFor(() => expect(root.querySelector('button')).toBeTruthy())
    root.querySelector('button')!.click()
    expect(fetch).toHaveBeenCalledWith('/portal/api/pairings', expect.objectContaining({
      method: 'PUT', body: JSON.stringify({ first: 'a'.repeat(64), second: 'b'.repeat(64), linked: true }),
    }))
    await vi.waitFor(() => {
      expect(fetch).toHaveBeenCalledTimes(3)
      expect(root.querySelector('button')?.disabled).toBe(false)
    })
  } finally { app.unmount(); vi.unstubAllGlobals() }
})

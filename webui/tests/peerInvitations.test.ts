// @vitest-environment happy-dom
import { createApp, h, nextTick } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { expect, it, vi } from 'vitest'
import PeerInvitations from '../src/components/settings/PeerInvitations.vue'
import PortalPairing from '../src/portal/PortalPairing.vue'
import PortalDirectory from '../src/portal/PortalDirectory.vue'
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
  const state = history.state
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
    expect(root.querySelector('[role="status"]')).toBeTruthy()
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
    expect(history.state).toEqual({ ...state })
  } finally { app.unmount(); vi.unstubAllGlobals(); history.replaceState(state, '') }
})

it('keeps registration errors through background refresh until the codes change', async () => {
  const state = history.state
  const detail = '此设备中心未找到第二台设备的设备码。'
  const fetch = vi.fn(async (_url: string, init: RequestInit) => init.method === 'PUT'
    ? Response.json({ detail }, { status: 400 })
    : Response.json({ pairs: [] }))
  vi.stubGlobal('fetch', fetch)
  vi.useFakeTimers()
  const root = document.createElement('div')
  const app = createApp(PortalPairing)
  app.mount(root)
  try {
    expect(root.textContent).toContain(location.hostname)
    const inputs = root.querySelectorAll('input')
    inputs.forEach((input, index) => {
      input.value = (index === 0 ? 'a' : 'b').repeat(64)
      input.dispatchEvent(new Event('input'))
    })
    await vi.advanceTimersByTimeAsync(0)
    root.querySelector('button')!.click()
    await vi.advanceTimersByTimeAsync(5000)
    expect(fetch).toHaveBeenCalledTimes(3)
    expect(root.querySelector('[role="alert"]')?.textContent).toBe(detail)
    expect(root.querySelector('button')?.disabled).toBe(false)
    inputs[1]!.value = 'c'.repeat(64)
    inputs[1]!.dispatchEvent(new Event('input'))
    await nextTick()
    expect(root.querySelector('[role="alert"]')).toBeNull()
  } finally {
    app.unmount()
    vi.useRealTimers()
    vi.unstubAllGlobals()
    history.replaceState(state, '')
  }
})

it('keeps the admin sheet and completed code on return, and clears the draft on explicit close', async () => {
  const state = history.state
  const href = location.href
  history.replaceState({ unrelated: 1 }, '')
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ pairs: [] })))
  const root = document.createElement('div')
  document.body.append(root)
  const mount = () => {
    const app = createApp(PortalDirectory, {
      busy: false, error: '', devices: [], enrollments: [], signedIn: true, managePairs: true,
    })
    app.mount(root)
    return app
  }
  let app = mount()
  try {
    root.querySelector<HTMLButtonElement>('.directory-content button')!.click()
    await nextTick()
    const dialog = root.querySelector<HTMLDialogElement>('dialog[open]')!
    const [first, second] = dialog.querySelectorAll('input')
    first!.value = 'A'.repeat(64)
    first!.dispatchEvent(new Event('input'))
    second!.value = 'invalid paste'
    second!.dispatchEvent(new Event('input'))
    await nextTick()
    window.dispatchEvent(new Event('blur'))
    window.dispatchEvent(new Event('focus'))
    dialog.click()
    await nextTick()
    expect(dialog.open).toBe(true)
    expect(location.href).toBe(href)
    expect(JSON.stringify(history.state)).not.toContain('invalid paste')

    app.unmount()
    app = mount()
    await nextTick()
    const restored = root.querySelector<HTMLDialogElement>('dialog[open]')!
    expect([...restored.querySelectorAll('input')].map(input => input.value)).toEqual(['a'.repeat(64), ''])
    restored.querySelector<HTMLButtonElement>('.dialog-close-button')!.click()
    await nextTick()
    expect(restored.open).toBe(false)
    expect(history.state).toEqual({ unrelated: 1 })
  } finally {
    app.unmount()
    root.remove()
    vi.unstubAllGlobals()
    history.replaceState(state, '')
  }
})

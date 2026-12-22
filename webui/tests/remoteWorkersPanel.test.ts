// @vitest-environment happy-dom
import { createApp } from 'vue'
import { expect, it, vi } from 'vitest'
import { ApiHttpError } from '../src/api'
import { isLocalDesktop } from '../src/desktopEnvironment'
import { peerApi } from '../src/peerNetworkApi'
import RemoteWorkersPanel from '../src/components/settings/RemoteWorkersPanel.vue'
import { t } from '../src/i18n'
import { listRemoteWorkers, type RegisteredRemoteWorker } from '../src/remoteWorkerApi'

vi.mock('../src/remoteWorkerApi', () => ({ listRemoteWorkers: vi.fn() }))
vi.mock('../src/desktopEnvironment', () => ({ isLocalDesktop: vi.fn(() => false) }))
vi.mock('../src/peerNetworkApi', async importOriginal => ({
  ...await importOriginal<typeof import('../src/peerNetworkApi')>(), peerApi: vi.fn(),
}))

function runtime(connection_kind: 'lan' | 'coordinator', id: string): RegisteredRemoteWorker {
  return {
    connection_kind, host_peer_id: id, worker_id: `peer:${id}:runtime:${id}`,
    display_name: 'Desktop', host_kind: 'runtime', workspace_path: '/work', online: true, capabilities: [],
  }
}

it('opens each paired runtime using its host ID and excludes execution-only workers', async () => {
  const lan = runtime('lan', 'a'.repeat(64))
  const cloud = runtime('coordinator', 'b'.repeat(64))
  vi.mocked(listRemoteWorkers).mockResolvedValue([
    lan, cloud, { ...runtime('coordinator', 'c'.repeat(64)), online: false },
    { ...lan, host_kind: 'worker', worker_id: 'registered' },
    { ...cloud, connection_kind: 'direct', host_peer_id: undefined, worker_id: 'direct' },
  ])
  const open = vi.spyOn(window, 'open').mockReturnValue(null)
  const app = createApp(RemoteWorkersPanel)
  const root = document.createElement('div')
  app.mount(root)
  try {
    await vi.waitFor(() => expect(root.querySelectorAll('article')).toHaveLength(5))
    const buttons = [...root.querySelectorAll('article button')]
    expect(buttons).toHaveLength(3)
    expect(buttons[2]!.disabled).toBe(true)
    for (const button of buttons) {
      expect(button.textContent?.trim()).toBe(t('settingsContent.peer.loadSharedBoard'))
      button.click()
    }
    expect(open.mock.calls).toEqual([lan, cloud].map(worker =>
      [`/peer-board/${worker.host_peer_id}`, '_blank', expect.stringContaining('popup,noopener')]))
  } finally { open.mockRestore(); app.unmount() }
})

it('launches through the Windows host and displays peer errors without opening browser tabs', async () => {
  const peer = 'b'.repeat(64)
  vi.mocked(isLocalDesktop).mockReturnValue(true)
  vi.mocked(listRemoteWorkers).mockResolvedValue([runtime('lan', peer)])
  const api = vi.mocked(peerApi)
    .mockRejectedValueOnce(new ApiHttpError(409, 'Update the other device'))
    .mockRejectedValueOnce(new ApiHttpError(404, 'Not found'))
    .mockResolvedValueOnce({ ok: true })
  const open = vi.spyOn(window, 'open').mockReturnValue(null)
  const app = createApp(RemoteWorkersPanel)
  const root = document.createElement('div')
  app.mount(root)
  try {
    const button = await vi.waitFor(() => {
      const element = root.querySelector('article button')
      expect(element).toBeTruthy()
      return element as HTMLButtonElement
    })
    button.click()
    button.click()
    await vi.waitFor(() => expect(root.querySelector('[role=alert]')?.textContent).toBe('Update the other device'))
    expect(api).toHaveBeenCalledExactlyOnceWith(`/${peer}/open-window`, 'POST')
    button.click()
    await vi.waitFor(() => expect(root.querySelector('[role=alert]')?.textContent).toBe(t('settingsContent.peer.updateDesktop')))
    button.click()
    await vi.waitFor(() => expect(root.querySelector('[role=alert]')).toBeNull())
    expect(api).toHaveBeenCalledTimes(3)
    expect(open).not.toHaveBeenCalled()
  } finally { open.mockRestore(); app.unmount(); vi.mocked(isLocalDesktop).mockReturnValue(false) }
})

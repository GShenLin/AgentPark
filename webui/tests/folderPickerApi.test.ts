import { beforeEach, expect, it, vi } from 'vitest'
const api = vi.hoisted(() => ({
  getActiveApiBase: vi.fn(() => 'http://selected-device'),
  listFiles: vi.fn(), listRemoteWorkerDirectories: vi.fn(), requestApiJson: vi.fn(),
}))
vi.mock('../src/api', () => api)
import { localDirectories, remoteDirectories } from '../src/folderPickerApi'

beforeEach(() => vi.clearAllMocks())

it('creates on the active runtime for desktop and mobile callers', async () => {
  await localDirectories.list('C:/Project')
  expect(api.listFiles).toHaveBeenCalledWith('C:/Project')
  await localDirectories.create('C:/Project', '项目 A')
  expect(api.requestApiJson).toHaveBeenCalledWith('http://selected-device', '/api/files/directories', {
    method: 'POST', body: JSON.stringify({ parent_path: 'C:/Project', name: '项目 A' }),
  })
})

it('keeps directory creation and browsing bound to the same remote worker', async () => {
  const directories = remoteDirectories('peer:target-device')
  await directories.list('/work')
  await directories.create('/work', 'new project')
  expect(api.listRemoteWorkerDirectories).toHaveBeenCalledWith('peer:target-device', '/work')
  expect(api.requestApiJson).toHaveBeenCalledWith('http://selected-device', '/api/remote-workers/directories/create', {
    method: 'POST', body: JSON.stringify({ worker_id: 'peer:target-device', parent_path: '/work', name: 'new project' }),
  })
})

it('propagates creation failures without pretending a directory was created', async () => {
  api.requestApiJson.mockRejectedValueOnce(new Error('Permission denied'))
  await expect(localDirectories.create('/work', 'denied')).rejects.toThrow('Permission denied')
})

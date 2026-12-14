import { beforeEach, expect, test, vi } from 'vitest'
import { ApiHttpError, requestApiJson } from '../src/api'
import { CHAT_FILE_CHUNK, chatTitle, DeviceChatUnavailableError, deviceChatApi } from '../src/deviceChatApi'
import { normalizePortCount } from '../src/components/agent-board/boardModel'
import { appendChatFiles, uploadChatFiles } from '../src/components/device-chat/deviceChatFiles'

vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<typeof import('../src/api')>(),
  getActiveApiBase: () => '/active-board',
  requestApiJson: vi.fn(),
}))

beforeEach(() => vi.clearAllMocks())

test('device messages open a room, edit membership by revision and send to that room', async () => {
  const api = deviceChatApi()
  await api.openRoom(['device-b'])
  expect(requestApiJson).toHaveBeenLastCalledWith('/active-board', '/api/device-chat/rooms', {
    method: 'POST', signal: undefined, body: JSON.stringify({ peer_ids: ['device-b'] }),
  })
  await api.updateGroup('group', 2, ['device-b'], 'Work')
  expect(requestApiJson).toHaveBeenLastCalledWith('/active-board', '/api/device-chat/rooms/group', {
    method: 'PATCH', signal: undefined, body: JSON.stringify({ revision: 2, peer_ids: ['device-b'], name: 'Work' }),
  })
  const reply = { id: 'reply', text: 'hello from inbox', attachments: [] }
  await api.send('room', 3, reply)
  expect(requestApiJson).toHaveBeenLastCalledWith('/active-board', '/api/device-chat/rooms/room/messages', {
    method: 'POST', signal: undefined, body: JSON.stringify({ ...reply, room_revision: 3 }),
  })
})

test('file links are scoped to the selected board, room, message and position', () => {
  const api = deviceChatApi()
  expect(api.previewUrl('room', 10, 1)).toBe('/active-board/api/device-chat/rooms/room/attachments/10/1?preview=true')
  expect(api.downloadUrl('room', 10, 1)).toBe('/active-board/api/device-chat/rooms/room/attachments/10/1')
})

test('deletes only the requested room on the active board', async () => {
  await deviceChatApi().deleteRoom('room')
  expect(requestApiJson).toHaveBeenLastCalledWith('/active-board', '/api/device-chat/rooms/room', {
    method: 'DELETE', signal: undefined,
  })
})

test('reads the active workspace avatar without loading the device chat directory', async () => {
  vi.mocked(requestApiJson).mockResolvedValueOnce({ avatar: 'fox' })
  await expect(deviceChatApi().profile()).resolves.toEqual({ avatar: 'fox' })
  expect(requestApiJson).toHaveBeenCalledWith('/active-board', '/api/device-chat/profile', {
    method: 'GET', signal: undefined,
  })
})

test('attachment selection limits file count, not total byte size', () => {
  const document = new File([new Uint8Array(4_100_003)], 'document.pdf')
  const image = new File(['x'], 'image.png')
  const limit = [document]
  expect(appendChatFiles([], limit)).toEqual(limit)
  expect(appendChatFiles(limit, [image])).toEqual([document, image])
  expect(limit).toEqual([document])
  expect(() => appendChatFiles(Array(5).fill(image), [image])).toThrow('5')
})

test('upload resumes at an acknowledged offset and stops requesting chunks after cancellation', async () => {
  const controller = new AbortController()
  const progress = vi.fn()
  const file = new File([new Uint8Array(3 * CHAT_FILE_CHUNK)], 'document.pdf')
  const api = { ...deviceChatApi(), offer: vi.fn().mockResolvedValue({ offsets: [CHAT_FILE_CHUNK] }),
    chunk: vi.fn().mockImplementation(async () => {
      controller.abort()
      return { offsets: [2 * CHAT_FILE_CHUNK] }
    }) }
  await expect(uploadChatFiles(api, 'room', 'id', [file], controller.signal, progress)).rejects.toMatchObject({ name: 'AbortError' })
  expect(api.chunk).toHaveBeenCalledTimes(1)
  expect(api.chunk.mock.calls[0].slice(0, 4)).toEqual(['room', 'id', 0, CHAT_FILE_CHUNK])
  expect(api.chunk.mock.calls[0][4].size).toBe(CHAT_FILE_CHUNK)
  expect(progress.mock.calls).toEqual([[CHAT_FILE_CHUNK], [2 * CHAT_FILE_CHUNK]])
})

test('group title includes offline participants and omits this device', () => {
  const devices = { me: 'local', ready: true, devices: [{ peer_id: 'b', name: '笔记本', online: false }, { peer_id: 'c', name: '台式机', online: true }] }
  expect(chatTitle(devices, { id: 'room', members: ['b', 'c', 'local'], revision: 3, owner_key: 'key', name: '', can_manage: true }))
    .toBe('笔记本、台式机')
  expect(normalizePortCount(0)).toBe(0)
  expect(normalizePortCount(null)).toBe(1)
})

test('distinguishes a missing chat API from a missing room and denied access', async () => {
  const api = deviceChatApi()
  const routeMissing = new ApiHttpError(404, 'Not Found')
  const roomMissing = new ApiHttpError(404, 'Device chat not found.')
  const denied = new ApiHttpError(403, 'Forbidden')
  vi.mocked(requestApiJson).mockRejectedValueOnce(routeMissing)
    .mockRejectedValueOnce(roomMissing).mockRejectedValueOnce(denied)
  await expect(api.directory()).rejects.toBeInstanceOf(DeviceChatUnavailableError)
  await expect(api.history('missing')).rejects.toBe(roomMissing)
  await expect(api.directory()).rejects.toBe(denied)
})

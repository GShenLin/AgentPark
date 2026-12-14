import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { copyPreviewImage, previewImageName, savePreviewImage } from '../src/imagePreviewActions'

const write = vi.fn().mockResolvedValue(undefined)
let clipboardItems: Record<string, Blob | Promise<Blob>>[]

beforeEach(() => {
  clipboardItems = []
  vi.stubGlobal('window', { location: { href: 'http://127.0.0.1:8788/' }, setTimeout: vi.fn() })
  vi.stubGlobal('navigator', { clipboard: { write } })
  vi.stubGlobal('ClipboardItem', class {
    constructor(data: Record<string, Blob | Promise<Blob>>) { clipboardItems.push(data) }
  })
})
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); vi.clearAllMocks() })

it('requests the clipboard within the click gesture before the image finishes loading', async () => {
  let response!: (response: Response) => void
  const blob = new Blob(['original'], { type: 'image/png' })
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(resolve => { response = resolve })))
  const pending = copyPreviewImage('/api/files/raw?path=photo.png')
  expect(write).toHaveBeenCalledOnce()
  expect(clipboardItems[0]?.['image/png']).toBeInstanceOf(Promise)
  response(new Response(blob))
  await pending
  expect(await clipboardItems[0]!['image/png']).toEqual(blob)
})

it('converts JPEG data to PNG before putting image bytes on the clipboard', async () => {
  const png = new Blob(['converted'], { type: 'image/png' })
  vi.stubGlobal('fetch', vi.fn(async () => new Response(new Blob(['jpeg'], { type: 'image/jpeg' }))))
  const draw = vi.fn()
  const context = { drawImage: draw }
  vi.stubGlobal('Image', class {
    naturalWidth = 640
    naturalHeight = 480
    decode = vi.fn().mockResolvedValue(undefined)
  })
  const canvas = { width: 0, height: 0, getContext: () => context, toBlob: (callback: BlobCallback) => callback(png) }
  vi.stubGlobal('document', { createElement: () => canvas })
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:source')
  const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
  await copyPreviewImage('/photo.jpg')
  expect(canvas.width).toBe(640)
  expect(canvas.height).toBe(480)
  expect(draw).toHaveBeenCalledOnce()
  expect(await clipboardItems[0]!['image/png']).toBe(png)
  expect(revoke).toHaveBeenCalledWith('blob:source')
})

it('reports a failed image read instead of copying an error response', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('denied', { status: 403 })))
  await expect(copyPreviewImage('/private.png')).rejects.toThrow('HTTP 403')
})

it('saves the original image bytes and file name instead of a rendered screenshot', async () => {
  const original = new Blob(['original-jpeg'], { type: 'image/jpeg' })
  const fetchImage = vi.fn(async () => new Response(original))
  const fileWrite = vi.fn()
  const fileClose = vi.fn()
  const destination = { createWritable: async () => new WritableStream({ write: fileWrite, close: fileClose }) }
  const picker = vi.fn().mockResolvedValue(destination)
  vi.stubGlobal('window', { location: { href: 'http://127.0.0.1:8788/' }, showSaveFilePicker: picker })
  vi.stubGlobal('fetch', fetchImage)
  const pending = savePreviewImage('/api/device-chat/attachment?preview=true', '原始图片.jpg')
  expect(picker).toHaveBeenCalledWith({ suggestedName: '原始图片.jpg' })
  expect(fetchImage).not.toHaveBeenCalled()
  await pending
  expect(new TextDecoder().decode(fileWrite.mock.calls[0]![0])).toBe('original-jpeg')
  expect(fileClose).toHaveBeenCalledOnce()
})

it('leaves the destination untouched when the preview closes before saving', async () => {
  const abort = vi.fn()
  vi.stubGlobal('window', {
    location: { href: 'http://127.0.0.1:8788/' },
    showSaveFilePicker: async () => ({ createWritable: async () => new WritableStream({ abort }) }),
  })
  vi.stubGlobal('fetch', vi.fn(async () => new Response(new Blob(['png'], { type: 'image/png' }))))
  const controller = new AbortController()
  const pending = savePreviewImage('/photo.png', 'photo.png', controller.signal)
  controller.abort()
  await expect(pending).rejects.toThrow()
  expect(abort).not.toHaveBeenCalled()
})

it('derives file names from workspace paths and keeps data URLs out of the saved name', () => {
  expect(previewImageName('/api/files/raw?path=D%3A%2Fimages%2F%E5%8F%82%E8%80%83.webp')).toBe('参考.webp')
  expect(previewImageName('data:image/png;base64,AAAA')).toBe('image.png')
  expect(previewImageName('blob:http://127.0.0.1:8788/opaque', undefined, 'image/jpeg')).toBe('image.jpg')
})

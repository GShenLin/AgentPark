import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { MessageChannel } from 'node:worker_threads'
import { expect, test } from 'vitest'

const chunkSize = 256 * 1024
const url = `https://device.example/api/device-chat/rooms/${'b'.repeat(64)}/attachments/1/0`
const board = `https://device.example/board/${'a'.repeat(64)}`

function cloudAttachment(size: number, truncateSecond = false) {
  const ranges: string[] = []
  let fetchHandler: ((event: unknown) => void) | undefined
  const client = {
    url: board,
    postMessage({ headers }: { headers: Record<string, string> }, [port]: [MessageChannel['port2']]) {
      const range = headers.range!
      ranges.push(range)
      const [, first, last] = /^bytes=(\d+)-(\d+)$/.exec(range)!
      const start = Number(first)
      const end = Math.min(size, Number(last) + 1)
      const body = new Uint8Array(end - start - (truncateSecond && start > 0 ? 1 : 0)).fill(start / chunkSize).buffer
      port.postMessage({ status: size === 0 ? 200 : 206, body, headers: {
        ...(size ? { 'content-range': `bytes ${start}-${end - 1}/${size}` } : {}),
        'content-type': 'application/octet-stream', 'content-disposition': 'attachment; filename=report.bin',
      } }, [body])
      port.close()
    },
  }
  runInNewContext(readFileSync(new URL('../public/portal-sw.js', import.meta.url), 'utf8'), {
    Headers, URL, Response, Uint8Array, MessageChannel, ReadableStream, setTimeout, clearTimeout,
    self: {
      location: new URL(board), clients: { get: async () => client },
      addEventListener(name: string, handler: typeof fetchHandler) { if (name === 'fetch') fetchHandler = handler },
    },
  })
  const response = new Promise<Response>(resolve => {
    fetchHandler!({ request: new Request(url), clientId: 'board', respondWith: resolve })
  })
  return { response, ranges }
}

test('cloud attachment streams multiple bounded RPCs and keeps attachment headers', async () => {
  const { response, ranges } = cloudAttachment(2 * chunkSize + 3)
  const download = await response
  expect(download.status).toBe(200)
  expect(download.headers.get('content-length')).toBe(String(2 * chunkSize + 3))
  expect(download.headers.get('content-disposition')).toBe('attachment; filename=report.bin')
  const data = new Uint8Array(await download.arrayBuffer())
  expect([...data.slice(-4)]).toEqual([1, 2, 2, 2])
  expect(ranges).toEqual([`bytes=0-${chunkSize - 1}`, `bytes=${chunkSize}-${2 * chunkSize - 1}`, `bytes=${2 * chunkSize}-${2 * chunkSize + 2}`])
})

test('cloud attachment reports a truncated chunk rather than accepting a partial download', async () => {
  const { response } = cloudAttachment(chunkSize + 3, true)
  await expect((await response).arrayBuffer()).rejects.toThrow('Incomplete Board attachment chunk')
})

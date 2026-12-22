import { readFileSync } from 'node:fs'
import { runInNewContext } from 'node:vm'
import { expect, it, vi } from 'vitest'

const origin = 'http://127.0.0.1:8766'
const scope = origin + '/peer-board/'
const peer = 'a'.repeat(64)

function pairedWorker() {
  const fetch = vi.fn(async (_url: string, _init: RequestInit) => Response.json({
    status: 200, headers: { 'content-type': 'application/json' }, body: btoa('{"remote":true}'),
  }))
  let handle!: (event: unknown) => void
  runInNewContext(readFileSync(new URL('../public/portal-sw.js', import.meta.url), 'utf8'), {
    Headers, URL, Response, Uint8Array, atob, btoa, fetch,
    self: {
      location: new URL(origin + '/portal-sw.js'), registration: { scope },
      clients: { get: async (url: string) => url ? { url } : undefined },
      addEventListener(name: string, handler: typeof handle) { if (name === 'fetch') handle = handler },
    },
  })
  function send(clientId: string, request: Request) {
    return new Promise<Response>(resolve => handle({ clientId, request, respondWith: resolve }))
  }
  return { fetch, send }
}

it('binds the Board API to the originating peer and forwards a mutation once', async () => {
  const { fetch, send } = pairedWorker()
  const path = '/api/nodes/instances/abc/sessions?graph_id=default'
  const request = new Request(origin + path, {
    method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: 'local' }, body: '{}',
  })
  const response = await send(scope + peer, request)
  expect(await response.json()).toEqual({ remote: true })
  expect(fetch).toHaveBeenCalledTimes(1)
  const [url, init] = fetch.mock.calls[0]!
  expect(url).toBe(`/api/peers/${peer}/call`)
  expect(JSON.parse(String(init.body))).toEqual({
    operation: 'board_http',
    http: { method: 'POST', path, headers: { 'content-type': 'application/json' }, body: btoa('{}') },
  })
})

it('never sends a request to the local workspace on a missing client, bad route or dropped link', async () => {
  const { fetch, send } = pairedWorker()
  for (const url of ['', origin + '/', scope + 'invalid']) {
    expect((await send(url, new Request(origin + '/api/graphs'))).status).toBe(503)
  }
  expect(fetch).not.toHaveBeenCalled()
  fetch.mockResolvedValueOnce(Response.json({ detail: 'Disconnected' }, { status: 409 }))
  const failed = await send(scope + peer, new Request(origin + '/api/workspace/bootstrap'))
  expect(failed.status).toBe(409)
  expect(await failed.json()).toEqual({ detail: 'Disconnected' })
  expect(fetch).toHaveBeenCalledTimes(1)
})

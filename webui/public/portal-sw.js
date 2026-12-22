/* Route each Board document to its own browser or backend P2P session. */
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()))
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()))

// Leave capacity on the eight-request channel for device messages and other callers.
const queues = new Map()
async function pairedRequest(peer, http, body) {
  let queue = queues.get(peer)
  if (!queue) queues.set(peer, queue = { active: 0, waiting: [] })
  if (queue.active >= 6) await new Promise(resolve => queue.waiting.push(resolve))
  else queue.active++
  try {
    const bytes = new Uint8Array(body)
    let binary = ''
    for (let i = 0; i < bytes.length; i += 16000) binary += String.fromCharCode(...bytes.subarray(i, i + 16000))
    // Worker-originated fetches never re-enter this worker's fetch handler.
    const response = await fetch(`/api/peers/${peer}/call`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ operation: 'board_http', http: { ...http, body: btoa(binary) } }),
    })
    if (!response.ok) {
      return { status: response.status, body: await response.arrayBuffer(),
        headers: { 'content-type': response.headers.get('content-type') || 'text/plain' } }
    }
    const reply = await response.json()
    if (!Number.isInteger(reply?.status) || reply.status < 200 || reply.status > 599 ||
        typeof reply.body !== 'string' || !reply.headers || typeof reply.headers !== 'object') {
      throw new Error('Invalid remote Board response.')
    }
    return { ...reply, body: Uint8Array.from(atob(reply.body), c => c.charCodeAt(0)).buffer }
  } finally {
    const next = queue.waiting.shift()
    if (next) next()
    else if (--queue.active === 0) queues.delete(peer)
  }
}

async function peerRequest(client, request, overrides = {}) {
  const body = await request.clone().arrayBuffer()
  if (body.byteLength > 4 * 1024 * 1024) throw new Error('Board request exceeds 4 MiB.')
  const url = new URL(request.url)
  const headers = {}
  for (const key of ['content-type', 'range', 'last-event-id']) if (request.headers.has(key)) headers[key] = request.headers.get(key)
  Object.assign(headers, overrides)
  const http = { method: request.method, path: url.pathname + url.search, headers }
  if (typeof client === 'string') return pairedRequest(client, http, body)
  return new Promise((resolve, reject) => {
    const channel = new MessageChannel()
    const timeout = setTimeout(() => { channel.port1.close(); reject(new Error('Board transport timed out.')) }, 60000)
    channel.port1.onmessage = event => {
      clearTimeout(timeout); channel.port1.close()
      if (event.data.error) reject(new Error(event.data.error))
      else resolve(event.data)
    }
    client.postMessage({ kind: 'portal-http', ...http, body }, [channel.port2, body])
  })
}

const attachmentChunkSize = 256 * 1024
const chatAttachment = /^\/api\/device-chat\/rooms\/[a-f0-9]{64}(?:[a-f0-9]{32})?\/attachments\/\d+\/\d+$/

// A cloud Board RPC can buffer a single bounded chunk, not a whole file.
async function attachmentResponse(client, request) {
  const read = (start, end) => peerRequest(client, request, { range: `bytes=${start}-${end - 1}` })
  const first = await read(0, attachmentChunkSize)
  const headers = new Headers(first.headers)
  headers.set('Cache-Control', 'no-store')
  if (first.status !== 206) return new Response(first.body, { status: first.status, headers })
  const total = Number(/^bytes 0-\d+\/(\d+)$/.exec(headers.get('content-range') || '')?.[1])
  if (!Number.isSafeInteger(total) || total < 1) throw new Error('Invalid attachment size.')
  function validate(reply, start, end) {
    if (reply.status !== 206 || reply.headers['content-range'] !== `bytes ${start}-${end - 1}/${total}` ||
        reply.body.byteLength !== end - start) throw new Error('Incomplete Board attachment chunk.')
  }
  let offset = Math.min(total, attachmentChunkSize)
  validate(first, 0, offset)
  let stopped = false
  const stream = new ReadableStream({
    start(controller) { controller.enqueue(new Uint8Array(first.body)) },
    async pull(controller) {
      if (offset === total) { controller.close(); return }
      const end = Math.min(total, offset + attachmentChunkSize)
      const part = await read(offset, end)
      if (stopped) return
      validate(part, offset, end)
      controller.enqueue(new Uint8Array(part.body))
      offset = end
    },
    cancel() { stopped = true },
  })
  headers.delete('content-range')
  headers.delete('accept-ranges')
  headers.set('Content-Length', String(total))
  return new Response(stream, { headers })
}

async function boardFetch(event) {
  const source = await self.clients.get(event.clientId)
  const path = source && new URL(source.url).pathname
  const paired = self.registration?.scope === self.location.origin + '/peer-board/'
  const client = paired ? /^\/peer-board\/([a-f0-9]{64})$/.exec(path)?.[1] : source
  if (paired && !client) return new Response('Remote workspace unavailable', { status: 503 })
  if (!paired && (!client || !/^\/board\/[a-f0-9]{64}$/.test(path))) return fetch(event.request)
  const url = new URL(event.request.url)
  if (url.pathname === '/api/app/events/stream') {
    let stopped = false
    let cursor = event.request.headers.get('last-event-id') || undefined
    const stream = new ReadableStream({
      async pull(controller) {
        if (stopped) return
        try {
          const reply = await peerRequest(client, event.request, cursor === undefined ? {} : { 'last-event-id': cursor })
          if (stopped) return
          if (reply.status !== 200) throw new Error('Board event stream rejected the request.')
          cursor = reply.headers['x-peer-event-cursor']
          if (typeof cursor !== 'string') throw new Error('Board event cursor is missing.')
          controller.enqueue(new Uint8Array(reply.body))
        } catch (error) { if (!stopped) { stopped = true; controller.error(error) } }
      },
      cancel() { stopped = true },
    })
    return new Response(stream, { headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' } })
  }
  try {
    if (event.request.method === 'GET' && chatAttachment.test(url.pathname) && !event.request.headers.has('range')) {
      return await attachmentResponse(client, event.request)
    }
    const reply = await peerRequest(client, event.request)
    const headers = new Headers(reply.headers)
    headers.set('Cache-Control', 'no-store')
    return new Response([204, 205, 304].includes(reply.status) ? null : reply.body, { status: reply.status, headers })
  } catch (error) {
    return new Response(JSON.stringify({ detail: String(error) }), { status: 502, headers: { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' } })
  }
}

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url)
  if (url.origin !== self.location.origin || (!url.pathname.startsWith('/api/') && !url.pathname.startsWith('/memories/'))) return
  event.respondWith(boardFetch(event))
})

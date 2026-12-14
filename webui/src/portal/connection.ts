import { createIdentity, verifySignal, SIGNAL_TTL_SECONDS } from './crypto'
import { BrowserPeerRpc } from './rpc'
import { connectionLabel, parseIceLease } from './ice'
import { BoardOffer } from './BoardOffer'
import { ConnectionTimeline, type ConnectionProgress } from './connectionProgress'

export async function connectBoard(target: string, stunUrls: string[], onDisconnect: (error: string) => void, signal?: AbortSignal,
  onProgress: (progress: ConnectionProgress) => void = () => {}) {
  signal?.throwIfAborted()
  if (!window.isSecureContext || !crypto.subtle) throw new Error('Cloud Board requires HTTPS or a loopback development address.')
  if (stunUrls.some(url => !url.startsWith('stun:'))) throw new Error('Invalid STUN discovery address.')
  const identity = await createIdentity()
  signal?.throwIfAborted()
  const session = crypto.randomUUID().replace(/-/g, '')
  const pc = new RTCPeerConnection({ iceServers: stunUrls.map(urls => ({ urls })), iceTransportPolicy: 'all' })
  const channel = pc.createDataChannel('agentpark.v1', { ordered: true })
  const rpc = new BrowserPeerRpc(channel)
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/portal/connect`)
  let cleanupRequested = false
  let established = false
  let rejectReady: (reason: Error) => void = () => {}
  const closed = () => { if (!cleanupRequested) fail(new Error('连接已断开，请重新打开设备 Board。')) }
  const fail = (error: Error) => {
    if (cleanupRequested) return
    cleanupRequested = true
    timeline.close()
    rejectReady(error); if (established) onDisconnect(error.message)
    offer.close(); rpc.close(); pc.close(); ws.close()
  }
  const timeline = new ConnectionTimeline(onProgress, fail)
  const offer = new BoardOffer(pc, async packet => {
    if (cleanupRequested) return
    const body = { ...packet, target, session_id: session, public_key: identity.publicKey,
      expires_at: Math.floor(Date.now() / 1000) + SIGNAL_TTL_SECONDS }
    const signature = await identity.sign(body)
    if (!cleanupRequested) ws.send(JSON.stringify({ ...body, signature }))
  }, fail)
  const connected = new Promise<void>((resolve, reject) => {
    rejectReady = reject
    channel.onopen = () => { if (!cleanupRequested) { established = true; timeline.enter('connected'); resolve() } }
    channel.onclose = closed
    ws.onerror = () => fail(new Error('Unable to connect to the cloud portal. Check your login session.'))
    ws.onclose = () => { if (!cleanupRequested) fail(new Error('Cloud Board session ended. Sign in and reopen the Board.')) }
    pc.onconnectionstatechange = () => { if (pc.connectionState === 'failed') fail(new Error(`设备连接失败（${offer.diagnostic()}）。`)) }
  })
  let messages = Promise.resolve()
  ws.onmessage = event => {
    messages = messages.then(async () => {
      if (cleanupRequested) return
      const packet = JSON.parse(String(event.data))
      if (packet.kind === 'challenge') {
        ws.send(JSON.stringify({ public_key: identity.publicKey, signature: await identity.sign({ challenge: packet.challenge }) }))
      } else if (packet.kind === 'ready') {
        if (packet.peer_id !== identity.peerId) throw new Error('Browser identity acknowledgement mismatch.')
        if (packet.board_protocol !== 'trickle-ice-v1') throw new Error('云端连接服务版本过旧，请更新授权服务器。')
        const lease = parseIceLease(packet.ice)
        pc.setConfiguration({ iceServers: [...stunUrls.map(urls => ({ urls })), ...lease.ice_servers], iceTransportPolicy: 'all' })
        await offer.start()
        if (!cleanupRequested) timeline.enter('device')
      } else if (packet.kind === 'signal') {
        await verifySignal(packet.signal, target, identity.peerId, session)
        if (cleanupRequested) return
        if (packet.signal.kind === 'board_failure') throw new Error(packet.signal.code === 'negotiation_timeout'
          ? '设备连接协商超时，正在重新连接。' : '设备无法完成连接协商，正在重新连接。')
        await pc.setRemoteDescription({ type: 'answer', sdp: packet.signal.sdp })
        if (!cleanupRequested && !established) timeline.enter('transport')
      } else if (packet.kind === 'error') throw new Error(String(packet.error))
      else throw new Error('Unknown portal signaling packet.')
    }).catch(cause => fail(cause instanceof Error ? cause : new Error(String(cause))))
  }
  timeline.enter('cloud')
  const abort = () => fail(new DOMException('Board connection cancelled.', 'AbortError'))
  signal?.addEventListener('abort', abort, { once: true })
  if (signal?.aborted) abort()
  try {
    await connected
  } catch (error) {
    if (!cleanupRequested) { cleanupRequested = true; offer.close(); rpc.close(); pc.close(); ws.close() }
    throw error
  }
  finally { timeline.close(); signal?.removeEventListener('abort', abort) }
  return { rpc, timings: timeline.events, async describeTransport() { return connectionLabel(await pc.getStats()) },
    close() { cleanupRequested = true; offer.close(); rpc.close(); pc.close(); ws.close() } }
}

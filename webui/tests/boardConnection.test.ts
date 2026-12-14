import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const verified = vi.hoisted(() => vi.fn(async () => {}))
vi.mock('../src/portal/crypto', () => ({
  SIGNAL_TTL_SECONDS: 120, verifySignal: verified,
  createIdentity: async () => ({ peerId: 'browser', publicKey: 'public-key', sign: async () => 'signature' }),
}))
vi.mock('../src/portal/rpc', () => ({ BrowserPeerRpc: class { close = vi.fn() } }))
import { connectBoard } from '../src/portal/connection'

class Socket {
  static latest: Socket
  onmessage?: (event: { data: string }) => void
  onclose?: () => void
  onerror?: () => void
  send = vi.fn()
  close = vi.fn()
  constructor() { Socket.latest = this }
  receive(packet: object) { this.onmessage?.({ data: JSON.stringify(packet) }) }
}
class Peer extends EventTarget {
  static latest: Peer
  connectionState = 'new'
  iceGatheringState = 'new'
  onconnectionstatechange?: () => void
  channel: { onopen?: () => void; onclose?: () => void } = {}
  createDataChannel() { return this.channel }
  createOffer = vi.fn(async () => ({ sdp: 'offer', type: 'offer' }))
  setLocalDescription = vi.fn(async () => {})
  setRemoteDescription = vi.fn(async () => {})
  setConfiguration = vi.fn()
  close = vi.fn()
  constructor() { super(); Peer.latest = this }
}
beforeEach(() => {
  verified.mockClear()
  vi.stubGlobal('window', { isSecureContext: true })
  vi.stubGlobal('location', { protocol: 'https:', host: 'board.test' })
  vi.stubGlobal('WebSocket', Socket)
  vi.stubGlobal('RTCPeerConnection', Peer)
})
afterEach(() => vi.unstubAllGlobals())
async function signalReady() {
  await vi.waitFor(() => expect(Socket.latest.onmessage).toBeTypeOf('function'))
  Socket.latest.receive({ kind: 'challenge', challenge: 'test' })
  Socket.latest.receive({ kind: 'ready', peer_id: 'browser', board_protocol: 'trickle-ice-v1',
    ice: { ice_servers: [], expires_at: Math.floor(Date.now() / 1000) + 100 } })
  await vi.waitFor(() => expect(Peer.latest.setLocalDescription).toHaveBeenCalledOnce())
}
describe('Board connection lifetime', () => {
  it('reports phases and returns an established channel with timing evidence', async () => {
    const progress = vi.fn(), disconnected = vi.fn()
    const result = connectBoard('device', [], disconnected, undefined, progress)
    await signalReady()
    Socket.latest.receive({ kind: 'signal', signal: { kind: 'answer', sdp: 'answer' } })
    await vi.waitFor(() => expect(Peer.latest.setRemoteDescription).toHaveBeenCalledOnce())
    Peer.latest.channel.onopen?.()
    const connected = await result
    expect(progress.mock.calls.map(([value]) => value.stage)).toEqual(['cloud', 'device', 'transport', 'connected'])
    expect(connected.timings).toHaveLength(4)
    expect(disconnected).not.toHaveBeenCalled()
    connected.close()
    expect(Peer.latest.close).toHaveBeenCalledOnce()
  })
  it('fails immediately on an authenticated device failure and cleans transports', async () => {
    const result = expect(connectBoard('device', [], vi.fn())).rejects.toThrow('设备无法完成')
    await signalReady()
    Socket.latest.receive({ kind: 'signal', signal: { kind: 'board_failure', code: 'negotiation_failed' } })
    await result
    expect(verified).toHaveBeenCalledOnce()
    expect(Peer.latest.setRemoteDescription).not.toHaveBeenCalled()
    expect(Peer.latest.close).toHaveBeenCalledOnce()
    expect(Socket.latest.close).toHaveBeenCalledOnce()
  })
  it('cancels pending setup and ignores late messages without leaking resources', async () => {
    const controller = new AbortController()
    const result = expect(connectBoard('device', [], vi.fn(), controller.signal)).rejects.toMatchObject({ name: 'AbortError' })
    await signalReady()
    controller.abort()
    Socket.latest.receive({ kind: 'signal', signal: { kind: 'answer', sdp: 'late' } })
    await result
    expect(Peer.latest.setRemoteDescription).not.toHaveBeenCalled()
    // Closing is idempotent at the WebRTC API, including failure unwind.
    expect(Peer.latest.close).toHaveBeenCalled()
  })
})

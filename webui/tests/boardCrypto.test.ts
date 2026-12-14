import { createPublicKey, generateKeyPairSync, sign, verify, webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { canonical, createIdentity, decodeBase64, encodeBase64, publicPeerId, verifySignal } from '../src/portal/crypto'

beforeEach(() => {
  const unsupported = () => { throw new DOMException('Algorithm: Unrecognized name', 'NotSupportedError') }
  vi.stubGlobal('crypto', {
    getRandomValues: webcrypto.getRandomValues.bind(webcrypto),
    subtle: {
      digest: webcrypto.subtle.digest.bind(webcrypto.subtle),
      generateKey: unsupported, importKey: unsupported, sign: unsupported, verify: unsupported,
    },
  })
})
afterEach(() => vi.unstubAllGlobals())

describe('Board Ed25519 interoperability without native browser Ed25519', () => {
  it('generates distinct identities whose challenge signatures verify in OpenSSL', async () => {
    const identity = await createIdentity()
    expect((await createIdentity()).peerId).not.toBe(identity.peerId)
    const key = createPublicKey({
      key: Buffer.concat([Buffer.from('302a300506032b6570032100', 'hex'), decodeBase64(identity.publicKey)]),
      format: 'der', type: 'spki',
    })
    const challenge = { challenge: 'a'.repeat(64) }
    expect(verify(null, canonical(challenge), key, decodeBase64(await identity.sign(challenge)))).toBe(true)
  })

  it('verifies device answers and rejects tampering and incorrect bindings', async () => {
    const keys = generateKeyPairSync('ed25519')
    const publicKey = encodeBase64(keys.publicKey.export({ format: 'der', type: 'spki' }).subarray(-32))
    const peer = await publicPeerId(publicKey)
    const body = { kind: 'answer', public_key: publicKey, target: 'browser', session_id: 'session',
      expires_at: Math.floor(Date.now() / 1000) + 60, sdp: 'v=0\r\n' }
    const packet = { ...body, signature: encodeBase64(sign(null, canonical(body), keys.privateKey)) }
    await expect(verifySignal(packet, peer, 'browser', 'session')).resolves.toBeUndefined()
    await expect(verifySignal({ ...packet, sdp: 'tampered' }, peer, 'browser', 'session')).rejects.toThrow('signature')
    await expect(verifySignal(packet, peer, 'other', 'session')).rejects.toThrow('session')
    await expect(verifySignal(packet, '0'.repeat(64), 'browser', 'session')).rejects.toThrow('fingerprint')
    await expect(verifySignal({ ...packet, expires_at: 1 }, peer, 'browser', 'session')).rejects.toThrow('signature')
    await expect(verifySignal({ ...packet, expires_at: 0 }, peer, 'browser', 'session')).rejects.toThrow('invalid')
    const skewedBody = { ...body, expires_at: Math.floor(Date.now() / 1000) + 3600 }
    const skewedPacket = { ...skewedBody, signature: encodeBase64(sign(null, canonical(skewedBody), keys.privateKey)) }
    await expect(verifySignal(skewedPacket, peer, 'browser', 'session')).resolves.toBeUndefined()
  })

  it('rejects small-order public keys using strict Ed25519 verification', async () => {
    const identityPoint = new Uint8Array(32)
    identityPoint[0] = 1
    const signature = new Uint8Array(64)
    signature[0] = 1
    const publicKey = encodeBase64(identityPoint)
    const packet = { kind: 'answer', public_key: publicKey, target: 'browser', session_id: 'session',
      expires_at: Math.floor(Date.now() / 1000) + 60, sdp: '', signature: encodeBase64(signature) }
    await expect(verifySignal(packet, await publicPeerId(publicKey), 'browser', 'session')).rejects.toThrow('signature')
  })
})

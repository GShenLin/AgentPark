import { ed25519 } from '@noble/curves/ed25519.js'

export const SIGNAL_TTL_SECONDS = 120

export function encodeBase64(data: Uint8Array): string {
  let text = ''
  for (let offset = 0; offset < data.length; offset += 16000) text += String.fromCharCode(...data.subarray(offset, offset + 16000))
  return btoa(text)
}
export function decodeBase64(text: string): Uint8Array<ArrayBuffer> {
  return Uint8Array.from(atob(text), c => c.charCodeAt(0))
}
export function canonical(data: Record<string, unknown>): Uint8Array<ArrayBuffer> {
  return new TextEncoder().encode(JSON.stringify(data, Object.keys(data).sort()))
}
export async function publicPeerId(publicKey: string): Promise<string> {
  const bytes = decodeBase64(publicKey)
  if (bytes.length !== 32) throw new Error('Invalid device public key.')
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  return Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('')
}
export async function createIdentity() {
  const privateKey = crypto.getRandomValues(new Uint8Array(32))
  const publicKey = encodeBase64(ed25519.getPublicKey(privateKey))
  return {
    publicKey,
    peerId: await publicPeerId(publicKey),
    async sign(body: Record<string, unknown>) {
      return encodeBase64(ed25519.sign(canonical(body), privateKey))
    },
  }
}
export async function verifySignal(body: Record<string, unknown>, expectedPeer: string, target: string, session: string) {
  if (body.target !== target || body.session_id !== session || !['answer', 'board_failure'].includes(String(body.kind))) throw new Error('Device answer does not match this Board session.')
  const expected = body.kind === 'answer' ? 'expires_at,kind,public_key,sdp,session_id,signature,target' : 'code,expires_at,kind,public_key,session_id,signature,target'
  if (Object.keys(body).sort().join(',') !== expected ||
      (body.kind === 'answer' && typeof body.sdp !== 'string') ||
      (body.kind === 'board_failure' && !['negotiation_failed', 'negotiation_timeout'].includes(String(body.code)))) throw new Error('Invalid device signaling contract.')
  const expires = Number(body.expires_at)
  if (!Number.isSafeInteger(expires) || expires <= 0) throw new Error('Device answer expiry is invalid.')
  if (await publicPeerId(String(body.public_key)) !== expectedPeer) throw new Error('Device fingerprint does not match the selected device.')
  const { signature, ...signed } = body
  if (!ed25519.verify(decodeBase64(String(signature)), canonical(signed), decodeBase64(String(body.public_key)), { zip215: false })) {
    throw new Error('Device answer signature is invalid.')
  }
}

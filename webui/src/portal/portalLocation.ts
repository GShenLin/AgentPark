export const deviceDirectoryPath = '/?devices=1'
export const portalLoginPath = '/?auth=login'
export const portalSwitchAccountPath = '/?auth=switch'
const phoneLoginParameter = 'phone_login'
const signInHash = /^#signin=([A-Za-z0-9_-]{1,640})$/

export function isExplicitPhoneLogin(search: string): boolean {
  return new URLSearchParams(search).get(phoneLoginParameter) === '1'
}

export function withPhoneLogin(path: string, phoneLogin: boolean): string {
  if (!phoneLogin) return path
  return path + (path.includes('?') ? '&' : '?') + phoneLoginParameter + '=1'
}

export const phoneDeviceDirectoryPath = withPhoneLogin(deviceDirectoryPath, true)

export function peerPortalOrigin(serverIp: string): string {
  const host = serverIp.includes(':') ? '[' + serverIp + ']' : serverIp
  return 'https://' + host
}

export function portalSignInUrl(origin: string, code: string): string {
  const url = new URL('/', origin)
  url.hash = 'signin=' + code
  return url.href
}

export function portalSignInCode(value: string, origin: string): string | undefined {
  const url = parseUrl(value)
  if (!url || url.origin !== origin || url.username || url.password || url.pathname !== '/' || url.search) return
  return signInHash.exec(url.hash)?.[1]
}

function parseUrl(value: string): URL | undefined {
  try { return new URL(value) } catch { return undefined }
}

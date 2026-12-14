import { t } from '../i18n'

export async function signInToPortal(credentials: { password: string } | { code: string }) {
  const qr = 'code' in credentials
  const response = await fetch(qr ? '/portal/api/workspace-qr-login' : '/portal/api/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(credentials),
    cache: 'no-store',
    signal: AbortSignal.timeout(10000),
  })
  if (!response.ok) {
    const errors: Record<number, string> = {
      400: qr ? 'portal.invalidQr' : 'portal.invalidAdminPassword',
      401: qr ? 'portal.invalidQr' : 'portal.invalidAdminPassword',
      404: qr ? 'portal.updateServerForQr' : 'portal.updateServer',
      405: qr ? 'portal.updateServerForQr' : 'portal.updateServer',
      409: 'portal.computerUnavailable',
      429: 'portal.tryLater',
      503: 'portal.accountUnavailable',
    }
    throw new Error(t(errors[response.status] ?? 'portal.signInFailed'))
  }
  if (!qr) return
  const result: { device_id?: unknown } | null = await response.json()
  if (typeof result?.device_id !== 'string' || !/^[a-f0-9]{64}$/.test(result.device_id)) {
    throw new Error(t('portal.signInFailed'))
  }
  return result.device_id
}

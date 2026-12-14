import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { appErrorMessage } from '../src/appErrorMessage'

describe('Android error presentation', () => {
  beforeEach(() => vi.stubGlobal('navigator', { userAgent: 'Mobile AgentParkAndroid/0.3.12' }))
  afterEach(() => vi.unstubAllGlobals())

  it('preserves Chinese detail and translates the known expired sign-in response', () => {
    expect(appErrorMessage('Error: HTTP 409: 该局域网邀请已失效。')).toBe('该局域网邀请已失效。')
    expect(appErrorMessage('当前设备的 AgentPark 后端需要更新（HTTP 404）。')).toContain('当前设备')
    expect(appErrorMessage('HTTP 401: The workspace account session expired. Scan a new sign-in code.'))
      .toBe('登录已失效，请扫描电脑端的新登录二维码。')
  })

  it('uses HTTP codes and network errors without copying server or browser diagnostics to the message', () => {
    const original = Object.assign(new Error('Internal service detail'), { status: 403 })
    expect(appErrorMessage(original)).toBe('当前账号没有权限执行此操作。（HTTP 403）')
    expect(original.message).toBe('Internal service detail')
    expect(appErrorMessage('HTTP 502: <html>Bad Gateway</html>')).toContain('暂时无法连接目标服务')
    expect(appErrorMessage(new TypeError('Failed to fetch'))).toContain('请检查网络')
    expect(appErrorMessage(new DOMException('The operation timed out.', 'TimeoutError'))).toContain('操作超时')
    expect(appErrorMessage('连接失败：net::ERR_CONNECTION_RESET', '设备连接失败，请重新连接。')).toBe('设备连接失败，请重新连接。')
  })

  it('leaves browser and desktop error presentation unchanged', () => {
    vi.stubGlobal('navigator', { userAgent: 'Mozilla/5.0' })
    expect(appErrorMessage('Error: HTTP 403: Forbidden')).toBe('Error: HTTP 403: Forbidden')
    expect(appErrorMessage(null)).toBe('')
  })
})

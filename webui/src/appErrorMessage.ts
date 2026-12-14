const httpMessages: Readonly<Record<number, string>> = {
  400: '请求内容有误，请检查后重试。',
  401: '登录已失效，请重新登录。',
  403: '当前账号没有权限执行此操作。',
  404: '所需资源不存在，或连接的设备尚未提供此功能。',
  405: '连接的设备暂不支持此操作。',
  408: '请求超时，请检查连接后重试。',
  409: '当前状态已变化，或操作与现有设置冲突。请刷新后重试。',
  410: '链接或操作已失效，请重新发起。',
  413: '提交的内容太大，请减少内容或文件大小后重试。',
  415: '当前不支持这种内容格式。',
  422: '填写的内容未通过校验，请检查后重试。',
  429: '操作过于频繁，请稍后再试。',
  502: '暂时无法连接目标服务，请稍后重试。',
  503: '服务暂时不可用，请稍后重试。',
  504: '等待服务响应超时，请稍后重试。',
}

const knownDetails = new Map([
  ['Incorrect username or password.', '账号或密码错误。'],
  ['Manage peer connections from the local AgentPark backend.', '请在电脑端的 AgentPark 中管理设备互联，或检查当前账号是否有管理权限。'],
  ['Administrator permission is required.', '此操作需要管理员权限。'],
  ['The workspace account session expired. Scan a new sign-in code.', '登录已失效，请扫描电脑端的新登录二维码。'],
  ['Register this account first.', '请先注册这个账号。'],
  ['Device disconnected. Request outcome may be unknown.', '设备连接已断开，操作结果尚未确认。请重新连接后查看。'],
  ['Board is not connected.', '设备尚未连接，请连接后重试。'],
  ['Board connection is closed.', '设备连接已断开，请重新连接。'],
  ['Board request timed out; no automatic replay.', '等待设备响应超时，操作结果尚未确认。请重新连接后查看。'],
  ['Board send buffer timed out.', '向设备发送请求超时，请检查连接后重试。'],
  ['Unable to connect to the cloud portal. Check your login session.', '无法连接设备中心，请检查网络和登录状态。'],
  ['Cloud Board session ended. Sign in and reopen the Board.', '工作台会话已结束，请重新登录并打开工作台。'],
  ['Failed to fetch', '网络请求失败，请检查网络或设备连接后重试。'],
  ['Load failed', '网络请求失败，请检查网络或设备连接后重试。'],
])

const supportedTerms = /\b(?:AgentPark|Android|App|GitHub|Git|HTTP|HTTPS|IP|TLS|URL|API|OAuth|Codex|APK|SHA-256|WebRTC|Wi-Fi|LAN|QR|JSON|PDF|PNG|JPEG|MB|GB)\b/g
const localizedDetail = /^(?=.*\p{Script=Han})[\p{Script=Han}\p{Script=Common}\p{Script=Inherited}]+$/su

export function appErrorMessage(error: unknown, fallback = '操作失败，请稍后重试。'): string {
  if (error == null || error === '') return ''
  const message = error instanceof Error ? error.message : String(error)
  if (typeof navigator === 'undefined' || !/\bAgentParkAndroid\//.test(navigator.userAgent)) return message

  const response = /^HTTP ([45]\d{2})(?:\s*[:：]\s*([\s\S]*))?$/.exec(message.replace(/^\w*Error: /, '').trim())
  const detail = (response ? response[2] || '' : message.replace(/^\w*Error: /, '')).trim()
  const translation = knownDetails.get(detail)
  if (translation) return translation
  if (detail && detail.length <= 600 && localizedDetail.test(detail.replace(supportedTerms, ''))) return detail

  const taggedStatus = typeof error === 'object' && error !== null && 'status' in error ? error.status : undefined
  const status = typeof taggedStatus === 'number' ? taggedStatus : Number(response?.[1])
  const statusMessage = httpMessages[status] || (status >= 500 && status < 600 ? '服务处理失败，请稍后重试。' : '')
  if (statusMessage) return `${statusMessage}（HTTP ${status}）`

  if (error instanceof Error && error.name === 'AbortError') return '操作已取消，请重试。'
  if (error instanceof Error && error.name === 'TimeoutError') return '操作超时，请检查连接后重试。'
  if ((error instanceof Error && error.name === 'ApiNetworkError') || message.startsWith('Network request failed for ')) {
    return '网络请求失败，请检查网络或设备连接后重试。'
  }
  return fallback
}

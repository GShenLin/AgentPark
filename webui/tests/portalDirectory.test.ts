import { h } from 'vue'
import { renderToString } from 'vue/server-renderer'
import { expect, it, vi } from 'vitest'
import PortalDirectory from '../src/portal/PortalDirectory.vue'
import PortalWelcome from '../src/portal/PortalWelcome.vue'
import PortalSignIn from '../src/portal/PortalSignIn.vue'
import CurrentVersion from '../src/components/CurrentVersion.vue'
import AndroidAppActions from '../src/mobile/AndroidAppActions.vue'
import { accountAuthorization } from '../src/portal/personalApi'
import { isExplicitPhoneLogin, phoneDeviceDirectoryPath, portalLoginPath, portalSignInCode, portalSignInUrl, withPhoneLogin } from '../src/portal/portalLocation'
import type { Enrollment } from '../src/portal/portalDirectoryTypes'
import { setLocale, useI18n } from '../src/i18n'

it('lists approved computers after sign-in and only links reachable workspaces', async () => {
  const previousLocale = useI18n().locale.value
  vi.stubGlobal('window', {})
  vi.stubGlobal('navigator', { userAgent: 'Browser' })
  const enrollments: Enrollment[] = [
    { peer_id: 'one', name: 'Saved name', state: 'approved', requested_at: 0 },
    { peer_id: 'two', name: 'Offline computer', state: 'approved', requested_at: 0 },
    { peer_id: 'three', name: 'Disabled computer', state: 'approved', requested_at: 0 },
    { peer_id: 'five', name: 'Rejected computer', state: 'rejected', requested_at: 0 },
  ]
  const devices = [
    { peer_id: 'one', name: 'Live computer', portal_board: true, stun_urls: [] },
    { peer_id: 'three', name: 'Disabled computer', portal_board: false, stun_urls: [] },
    { peer_id: 'unregistered', name: 'Unregistered computer', portal_board: true, stun_urls: [] },
  ]
  try {
    setLocale('zh-CN')
    const html = await renderToString(h(PortalDirectory, { busy: false, error: '', devices, enrollments, signedIn: true, personalAccount: 'Alice' }))
    expect(html).not.toContain('设备接入申请')
    expect(html).toContain('已绑定的设备')
    expect(html).toContain('Live computer')
    expect(html).toContain('href="/board/one"')
    expect(html).toContain('刷新设备')
    expect(html).toContain('Offline computer')
    expect(html).toContain('离线')
    expect(html).toContain('Disabled computer')
    expect(html).not.toMatch(/href="\/board\/(two|three)|Saved name|Rejected computer|Unregistered computer/)
    const phone = await renderToString(h(PortalDirectory, { busy: false, error: '', devices, enrollments, signedIn: true, personalAccount: 'Alice', phoneLogin: true, canScanComputer: true }))
    expect(phone).toContain('href="/board/one?phone_login=1"')
    expect(phone).not.toContain('刷新设备')
    vi.stubGlobal('navigator', { userAgent: 'AgentParkAndroid/test' })
    const guest = await renderToString(h(PortalDirectory, { busy: false, error: '', devices, enrollments, signedIn: false, phoneLogin: true }))
    expect(guest).toContain('href="/__agentpark_android__/local-workspace"')
    expect(guest).toContain('href="/?auth=login&amp;phone_login=1"')
    expect(guest).not.toMatch(/已绑定的设备|Live computer|Offline computer|管理员设置设备互联|href="\/board\//)
    const admin = await renderToString(h(PortalDirectory, { busy: false, error: '', devices, enrollments, signedIn: true, managePairs: true }))
    expect(admin).toContain('管理员设置设备互联')
    expect(admin).not.toMatch(/已绑定的设备|Live computer|Offline computer/)
  } finally {
    vi.unstubAllGlobals()
    setLocale(previousLocale)
  }
})

it('shows the desktop welcome art before the mobile account and scanner choices', async () => {
  const previousLocale = useI18n().locale.value
  vi.stubGlobal('window', {})
  vi.stubGlobal('navigator', { userAgent: 'AgentParkAndroid/test' })
  try {
    setLocale('zh-CN')
    const welcome = await renderToString(h(PortalWelcome, { busy: false, error: '', qrMode: 'scan' }))
    expect(welcome).toContain('把 AI 变成你的协作团队')
    expect(welcome).toContain('workspace-robot.png')
    expect(welcome).toContain('登录')
    expect(welcome).toContain('注册账号')
    expect(welcome).not.toContain('我的')
    expect(welcome).not.toContain('agentpark.svg')
    expect(welcome).not.toContain('href="/__agentpark_android__/update"')
    expect(welcome).not.toContain('autocomplete="current-password"')
    const login = await renderToString(h(PortalSignIn, { busy: false, error: '', qrMode: 'scan' }))
    expect(login).toMatch(/aria-pressed="true"[^>]*>用户登录</)
    expect(login).toMatch(/aria-pressed="false"[^>]*>管理员登录</)
    expect(login).toMatch(/<h2 class="scan-title"[^>]*>连接电脑<\/h2>/)
    expect(login).toContain('打开摄像头')
    expect(login).toContain('其他登录方式')
    expect(login).not.toMatch(/账号密码登录|手机号登录|邮箱登录|autocomplete="username"/)
    vi.stubGlobal('location', { search: '?auth=switch' })
    const switching = await renderToString(h(PortalWelcome, { busy: false, error: '', qrMode: 'scan' }))
    expect(switching).toContain('切换账号')
    expect(switching).toContain('autocomplete="current-password"')
    const register = await renderToString(h(PortalSignIn, { busy: false, error: '', register: true, qrMode: 'scan' }))
    expect(register).toContain('手机短信注册')
    expect(register).toContain('邮箱注册')
    expect(register).toContain('账号密码注册')
    expect(register).toContain('确认密码')
    expect(register).not.toContain('管理员登录')
    expect(register).not.toContain('连接电脑')
    const desktopLogin = await renderToString(h(PortalSignIn, { busy: false, error: '', qrMode: 'display' }))
    expect(desktopLogin).toMatch(/<h2 class="scan-title"[^>]*>扫码登录<\/h2>/)
    expect(desktopLogin).toContain('其他登录方式')
    expect(desktopLogin).not.toMatch(/账号密码登录|手机号登录|邮箱登录|autocomplete="username"/)
    expect(desktopLogin).not.toContain('连接电脑')
  } finally {
    vi.unstubAllGlobals()
    setLocale(previousLocale)
  }
})

it('carries the phone login mode in the device directory and sign-in paths', () => {
  const origin = 'https://portal.example'
  expect(isExplicitPhoneLogin(new URL(phoneDeviceDirectoryPath, origin).search)).toBe(true)
  expect(isExplicitPhoneLogin(new URL(portalLoginPath, origin).search)).toBe(false)
  expect(withPhoneLogin(portalLoginPath, true)).toBe('/?auth=login&phone_login=1')
})

it('only accepts a portal sign-in QR from the active device center', () => {
  const origin = 'https://203.0.113.10'
  const code = 'a_-bc'.repeat(107)
  expect(portalSignInCode(portalSignInUrl(origin, code), origin)).toBe(code)
  expect(portalSignInCode(portalSignInUrl('https://other.example', code), origin)).toBeUndefined()
  expect(portalSignInCode(`${origin}/board/${'a'.repeat(64)}`, origin)).toBeUndefined()
  expect(portalSignInCode(`${origin}/?redirect=1#signin=${code}`, origin)).toBeUndefined()
  expect(portalSignInCode(`${origin}/#signin=${'a'.repeat(641)}`, origin)).toBeUndefined()
})

it('accepts account authorizations only from the selected center with the requested purpose', () => {
  const origin = 'https://portal.example'
  const code = 'x'.repeat(43)
  expect(accountAuthorization(origin + '/#browser=' + code, origin)).toEqual({ purpose: 'browser', code })
  expect(accountAuthorization(origin + '/#bind=' + code, origin)).toEqual({ purpose: 'bind', code })
  expect(accountAuthorization(origin + '/#signin=' + code, origin)).toBeUndefined()
  expect(accountAuthorization('https://other.example/#bind=' + code, origin)).toBeUndefined()
  expect(accountAuthorization(origin + '/?next=1#browser=' + code, origin)).toBeUndefined()
})

it('offers the manual computer link only when the device directory enables it', async () => {
  vi.stubGlobal('window', {})
  vi.stubGlobal('navigator', { userAgent: 'AgentParkAndroid/test' })
  try {
    const connected = await renderToString(h(AndroidAppActions))
    expect(connected).not.toContain('/__agentpark_android__/board-link')
    expect(connected).toContain('/__agentpark_android__/server')
    expect(connected).not.toContain('/__agentpark_android__/update')

    const directory = await renderToString(h(AndroidAppActions, { showComputerLink: true }))
    expect(directory).toContain('/__agentpark_android__/board-link')
  } finally {
    vi.unstubAllGlobals()
  }
})

it('uses the installed Android version row as the update action', async () => {
  try {
    vi.stubGlobal('navigator', { userAgent: 'AgentParkAndroid/0.3.3' })
    const android = await renderToString(h(CurrentVersion))
    expect(android).toContain('href="/__agentpark_android__/update"')
    expect(android).toContain('0.3.3')
    expect(android).not.toContain('class="update-dot"')

    vi.stubGlobal('navigator', { userAgent: 'Browser' })
    expect(await renderToString(h(CurrentVersion))).not.toContain('/__agentpark_android__/update')
  } finally {
    vi.unstubAllGlobals()
  }
})

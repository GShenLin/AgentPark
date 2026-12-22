<script setup lang="ts">
import { clearAndroidConversationNotices } from '../mobile/androidNotifications'
import { appErrorMessage } from '../appErrorMessage'
import { computed, defineAsyncComponent, onMounted, onUnmounted, provide, ref } from 'vue'
import { connectBoard } from './connection'
import { attachBoardWorker } from './workerBridge'
import { cloudBoardRestart } from './restartContext'
import { restartBoardConnection } from './restartConnection'
import { useBoardReconnect } from './useBoardReconnect'
import { cloudBoardSession, createBoardSession } from './boardSession'
import { cloudBoardControls } from './boardControls'
import { resumeBoardRequests, suspendBoardRequests } from './boardRequests'
import { prepareBoardWorker } from './prepareBoardWorker'
import { connectionStages, type ConnectionProgress } from './connectionProgress'
import PortalDirectory from './PortalDirectory.vue'
import PortalDevicePicker from './PortalDevicePicker.vue'
import PortalSignIn from './PortalSignIn.vue'
import PortalWelcome from './PortalWelcome.vue'
import PortalOfflineHistory from './PortalOfflineHistory.vue'
import type { Device, Enrollment } from './portalDirectoryTypes'
import { CoordinatorUnavailable, readPortalDirectory } from './portalDirectoryApi'
import { clearPairingDraft } from './portalPairingDraft'
import { deviceDirectoryPath, isExplicitPhoneLogin, portalLoginPath, portalSignInCode, withPhoneLogin } from './portalLocation'
import { signInToPortal } from './portalSignIn'
import { usePortalQrMode } from './usePortalQrMode'
import { usePortalOfflineHistory } from './usePortalOfflineHistory'
import { t } from '../i18n'
import brandIcon from '../assets/agentpark.svg?no-inline'
const loadBoardApp = () => import('../App.vue')
const BoardApp = defineAsyncComponent(loadBoardApp)
const devices = ref<Device[]>([])
const enrollments = ref<Enrollment[]>([])
const signedIn = ref(false)
const canManagePairs = ref(false)
const busy = ref(false)
const error = ref('')
const state = ref('')
const elapsedSeconds = ref(0)
let attemptStarted = 0
let elapsedTimer: ReturnType<typeof setInterval> | undefined
function connectionProgress(progress: ConnectionProgress) { state.value = connectionStages[progress.stage] }
const boardReady = ref(false)
const boardMounted = ref(false)
const devicePickerOpen = ref(false)
const devicePickerBusy = ref(false)
const devicePickerError = ref('')
let devicePickerRequest = false
const boardSession = createBoardSession()
provide(cloudBoardSession, boardSession)
const restarting = ref(false)
let restartAbort: AbortController | undefined
let connectionAbort: AbortController | undefined
const selectedId = ref(/^\/board\/([a-f0-9]{64})$/.exec(location.pathname)?.[1] || '')
const directoryPage = new URLSearchParams(location.search).get('devices') === '1'
const switchingAccount = location.pathname === '/' && new URLSearchParams(location.search).get('auth') === 'switch'
const directoryRequested = computed(() => directoryPage && !selectedId.value)
const qrEntry = location.hash?.startsWith('#signin=')
const initializing = ref(true)
const boundDeviceId = ref<string | null>(null)
const android = /\bAgentParkAndroid\//.test(navigator.userAgent)
const phoneLogin = isExplicitPhoneLogin(location.search ?? '')
const qrMode = usePortalQrMode(android, phoneLogin)
const directoryHref = withPhoneLogin(deviceDirectoryPath, phoneLogin)
const loginHref = withPhoneLogin(portalLoginPath, phoneLogin)
const lastBoardKey = 'agentpark.android.last-board'
const selected = computed(() => devices.value.find(device => device.peer_id === selectedId.value))
const coordinatorOffline = ref(false)
const personalAccount = ref('')
const passwordAccount = ref(false)
const offlineHistory = usePortalOfflineHistory(android,
  () => signedIn.value && boardSession.phase.value !== 'offline' ? selected.value : undefined)
const { access: historyAccess, open: historyOpen } = offlineHistory
let connection: Awaited<ReturnType<typeof connectBoard>> | undefined
let detachWorker: (() => void) | undefined
let timer: ReturnType<typeof setInterval> | undefined
let disposed = false
let sessionRevision = 0
let directoryRequestPending = false
provide(cloudBoardRestart, restartBoard)
provide(cloudBoardControls, {
  ready: boardReady, status: state, error, boundDeviceId,
  openDevicePicker, reconnect: reconnectBoard, logout,
  logoutAccount: () => logout('login'),
})
useBoardReconnect({
  ready: boardReady,
  canReconnect: () => !!selectedId.value && signedIn.value && !busy.value && !restarting.value && !disposed,
  reconnect: reconnectBoard,
  onError: cause => { error.value = String(cause) },
})

function disconnected(message: string) {
  boardSession.suspend()
  suspendBoardRequests()
  boardReady.value = false
  if (!restarting.value && !disposed) error.value = message
}

async function restartBoard(): Promise<{ ok: boolean }> {
  if (restarting.value) throw new Error('设备正在重启，请稍候。')
  if (!connection || !boardReady.value) throw new Error('请先连接设备。')
  restarting.value = true; boardReady.value = false; error.value = ''
  boardSession.suspend()
  suspendBoardRequests()
  state.value = '正在读取设备重启状态…'
  restartAbort = new AbortController()
  detachWorker?.(); detachWorker = undefined
  try {
    connection = await restartBoardConnection(connection, async signal => {
      await loadDevices()
      if (!signedIn.value) throw new Error('登录已过期，请重新登录。')
      const device = selected.value
      if (!device) throw new Error('设备尚未重新上线。')
      if (!device.portal_board) throw new Error('设备未开放 Board。')
      return connectBoard(device.peer_id, device.stun_urls, disconnected, signal, connectionProgress)
    }, message => { state.value = message }, restartAbort.signal)
    if (disposed) { connection.close(); throw new Error('页面已关闭。') }
    detachWorker = await attachBoardWorker(connection.rpc)
    await finishConnection()
    return { ok: true }
  } catch (cause) {
    connection?.close(); connection = undefined
    error.value = String(cause); state.value = '重启未确认完成'
    throw cause
  } finally { restarting.value = false; restartAbort = undefined }
}

async function restartFromHeader() {
  try { await restartBoard() } catch (cause) { error.value = String(cause) }
}

async function reconnectBoard() {
  if (busy.value || restarting.value || disposed) return
  boardSession.suspend()
  suspendBoardRequests()
  detachWorker?.(); detachWorker = undefined
  connection?.close(); connection = undefined
  boardReady.value = false
  await initialize()
}

async function finishConnection() {
  if (!connection) throw new Error('设备连接不存在。')
  const current = connection
  resumeBoardRequests()
  state.value = '正在恢复当前页面…'
  try { await boardSession.restore() }
  catch (cause) { suspendBoardRequests(); throw cause }
  if (disposed) return
  const transport = await current.describeTransport()
  if (disposed || connection !== current || boardSession.phase.value !== 'ready') throw new Error('连接已变化，正在恢复。')
  state.value = transport
  error.value = ''
  boardReady.value = true
  boardMounted.value = true
  if (android) window.localStorage.setItem(lastBoardKey, selectedId.value)
}

function restoreOfflineHistory(cause: unknown) {
  if (!(cause instanceof CoordinatorUnavailable)) return false
  coordinatorOffline.value = offlineHistory.restore()
  return coordinatorOffline.value
}

function openDevicePicker() {
  devicePickerOpen.value = true
  void refreshDevicePicker(true)
}

async function refreshDevicePicker(showProgress = false) {
  if (devicePickerRequest) return
  devicePickerRequest = true
  devicePickerBusy.value = showProgress
  try {
    await loadDevices()
    devicePickerError.value = ''
  } catch (cause) {
    devicePickerError.value = appErrorMessage(cause, '无法读取设备列表，请检查网络后重试。')
  } finally {
    devicePickerRequest = false
    devicePickerBusy.value = false
  }
}

function clearDirectory() {
  clearPairingDraft()
  devices.value = []
  enrollments.value = []
  personalAccount.value = ''
  passwordAccount.value = false
  boundDeviceId.value = null
  canManagePairs.value = false
  signedIn.value = false
  devicePickerOpen.value = false
  coordinatorOffline.value = false
}

async function loadDevices(expectedDeviceId?: string) {
  const revision = ++sessionRevision
  directoryRequestPending = true
  let result: Awaited<ReturnType<typeof readPortalDirectory>>
  try { result = await readPortalDirectory() }
  catch (cause) {
    if (disposed || revision !== sessionRevision) return
    throw cause
  } finally {
    if (revision === sessionRevision) directoryRequestPending = false
  }
  if (disposed || revision !== sessionRevision) return
  const { response, directory: data } = result
  if (!data) {
    const expired = signedIn.value || boardMounted.value
    const expiredMessage = boundDeviceId.value ? t('portal.rescanOnPhone') : '登录已过期，请重新登录。当前页面和草稿仍保留。'
    clearAndroidConversationNotices()
    clearDirectory()
    offlineHistory.clear()
    if (response.status === 403) {
      if (boardMounted.value) disconnected(t('mobile.deviceDirectoryUnavailable'))
      throw new Error(t('mobile.deviceDirectoryUnavailable'))
    }
    if (expired) disconnected(expiredMessage)
    restartAbort?.abort(new Error('登录已过期，请重新登录。'))
    return
  }
  const boundId = data.bound_device_id
  if (expectedDeviceId && boundId !== expectedDeviceId) throw new Error(t('portal.signInFailed'))
  passwordAccount.value = data.password_account === true
  personalAccount.value = data.personal_account ?? ''
  canManagePairs.value = data.administrator === true
  if (!canManagePairs.value) clearPairingDraft()
  boundDeviceId.value = boundId
  devices.value = data.devices
  enrollments.value = data.enrollments
  signedIn.value = true
  coordinatorOffline.value = false
  offlineHistory.accept(response)
  if (boundId && boundId !== selectedId.value && !directoryRequested.value) {
    location.replace(withPhoneLogin(`/board/${boundId}`, phoneLogin))
  }
}
async function openBoard() {
  if (!selectedId.value || !signedIn.value) return
  const device = selected.value
  if (!device && android && !boardMounted.value && !boundDeviceId.value) {
    location.replace(directoryHref)
    return
  }
  if (!device) throw new Error(t('portal.computerUnavailable'))
  if (!device.portal_board) throw new Error('这台设备未开放云端 Board 访问。')
  state.value = '正在准备连接…'
  attemptStarted = performance.now(); elapsedSeconds.value = 0
  clearInterval(elapsedTimer)
  elapsedTimer = setInterval(() => { elapsedSeconds.value = Math.floor((performance.now() - attemptStarted) / 1000) }, 1000)
  connectionAbort = new AbortController()
  const attempt = connectionAbort
  const prepared = prepareBoardWorker(attempt.signal)
  const component = loadBoardApp()
  try {
    await Promise.all([
      connectBoard(device.peer_id, device.stun_urls, disconnected, attempt.signal, connectionProgress).then(value => {
        if (disposed || attempt.signal.aborted) { value.close(); attempt.signal.throwIfAborted(); return }
        connection = value
        state.value = '连接已建立，正在准备页面…'
      }), prepared, component,
    ])
    if (disposed || !connection) return
    detachWorker = await attachBoardWorker(connection.rpc, prepared)
    await finishConnection()
    console.info('Board connection ready', { elapsedMs: Math.round(performance.now() - attemptStarted), stages: connection.timings })
  } catch (cause) {
    attempt.abort()
    detachWorker?.(); detachWorker = undefined
    connection?.close(); connection = undefined
    disconnected(String(cause))
    throw cause
  } finally { clearInterval(elapsedTimer); connectionAbort = undefined }
}
async function initialize() {
  error.value = ''; busy.value = true
  try {
    await loadDevices()
    if (android && !selectedId.value && signedIn.value && !location.hash && !new URLSearchParams(location.search).has('devices')) {
      const lastBoard = window.localStorage.getItem(lastBoardKey)
      if (devices.value.some(device => device.peer_id === lastBoard && device.portal_board)) {
        location.replace(withPhoneLogin(`/board/${lastBoard}`, phoneLogin))
        return
      }
    }
    await openBoard()
  } catch (cause) {
    if (restoreOfflineHistory(cause)) error.value = boardMounted.value ? t('mobile.coordinatorOffline') : ''
    else error.value = String(cause)
    state.value = '连接未完成'
  }
  finally { busy.value = false }
}
function signInAdmin(password: string) {
  return signIn({ password })
}

function signInCode(code: string) {
  return signIn({ code })
}

async function signIn(credentials: { password: string } | { code: string }) {
  if (busy.value || disposed) return
  busy.value = true; error.value = ''
  try {
    const deviceId = await signInToPortal(credentials)
    sessionRevision += 1
    clearDirectory()
    offlineHistory.clear()
    if (deviceId) {
      const boardPath = withPhoneLogin(`/board/${deviceId}`, phoneLogin)
      if (boardMounted.value) {
        location.replace(boardPath)
        return
      }
      selectedId.value = deviceId
      history.replaceState(history.state, '', boardPath)
    }
    await loadDevices(deviceId)
    if (!signedIn.value) throw new Error(t('portal.signInFailed'))
    detachWorker?.(); detachWorker = undefined
    connection?.close(); connection = undefined
    await openBoard()
  } catch (cause) { error.value = cause instanceof Error ? cause.message : t('portal.signInFailed') }
  finally { busy.value = false }
}
async function logout(destination: 'home' | 'login' = 'home') {
  const response = await fetch('/portal/api/logout', { method: 'POST' })
  if (!response.ok) throw new Error(`HTTP ${response.status}: ${await response.text()}`)
  sessionRevision += 1
  clearAndroidConversationNotices()
  clearDirectory()
  if (android) {
    window.localStorage.removeItem(lastBoardKey)
    await offlineHistory.discard()
  }
  connection?.close()
  location.replace(withPhoneLogin(destination === 'login' ? portalLoginPath : '/', phoneLogin))
}

function logoutFromPage() {
  void logout().catch(cause => { error.value = cause instanceof Error ? cause.message : String(cause) })
}
onMounted(async () => {
  if (qrEntry) {
    const code = portalSignInCode(location.href, location.origin)
    history.replaceState(history.state, '', location.pathname + location.search)
    if (code) await signInCode(code)
    else error.value = t('portal.invalidQr')
  } else if (!switchingAccount) await initialize()
  initializing.value = false
  if (!disposed) timer = setInterval(() => {
    if (!signedIn.value || busy.value || directoryRequestPending || globalThis.document?.hidden) return
    if (devicePickerOpen.value) void refreshDevicePicker()
    else if (!selectedId.value) void loadDevices().catch(cause => {
      if (!restoreOfflineHistory(cause)) error.value = String(cause)
    })
  }, 5000)
})
onUnmounted(() => { disposed = true; clearInterval(elapsedTimer); boardSession.suspend(); suspendBoardRequests(); restartAbort?.abort(); connectionAbort?.abort(); if (timer) clearInterval(timer); detachWorker?.(); connection?.close() })
</script>

<template>
  <div v-if="selectedId && (boardMounted || (signedIn && !coordinatorOffline))" class="portal-board" :class="{ mounted: boardMounted }">
    <header class="board-header">
      <a v-if="!boundDeviceId" :href="directoryHref">‹ 设备列表</a><strong><img :src="brandIcon" alt="" width="24" height="24">{{ selected?.name || 'AgentPark' }}</strong>
      <span role="status" aria-live="polite" :title="error ? appErrorMessage(error) : state" :class="{ online: boardReady }">{{ restarting ? '重启中' : boardReady ? state : signedIn ? (boardMounted ? '正在恢复连接…' : '正在连接…') : '请重新登录' }}</span>
      <button v-if="!boardReady && signedIn" :disabled="busy || restarting" @click="reconnectBoard">重试</button>
      <button :disabled="!boardReady || restarting" @click="restartFromHeader">{{ restarting ? '重启中…' : '更新并重启' }}</button>
      <button @click="logoutFromPage">退出登录</button>
    </header>
    <div v-if="boardMounted" class="retained-board">
      <div v-if="!signedIn" class="session-login">
        <strong>{{ t('portal.sessionExpired') }}</strong>
        <PortalSignIn :busy="busy" :error="error" :qr-mode="qrMode" @admin="signInAdmin" @qr="signInCode" @clear-error="error = ''" />
      </div>
      <div class="board-content"><BoardApp /></div>
      <div v-if="signedIn && !boardReady" class="mobile-connection-recovery" role="status">
        <span>{{ error ? appErrorMessage(error) : restarting ? '正在更新并重启…' : '正在恢复连接…' }}</span>
        <button :disabled="busy || restarting" @click="reconnectBoard">重新连接</button>
      </div>
    </div>
    <div v-else-if="error" class="connection-message" role="alert"><p>{{ appErrorMessage(error) }}</p><button :disabled="busy || restarting" @click="reconnectBoard">重新连接</button> <a v-if="!boundDeviceId" :href="directoryHref">返回设备列表</a></div>
    <p v-else-if="android || phoneLogin" class="phone-connection-status" role="status">{{ t('portal.openingComputer') }}</p>
    <div v-else class="connection-message"><h2>{{ restarting ? '正在更新并重启设备' : '正在打开设备 Board' }}</h2><p role="status">{{ state }}</p><p v-if="busy && !restarting">本次连接已等待 {{ elapsedSeconds }} 秒</p><p>{{ restarting ? '重启只请求一次，页面会等待新进程启动并自动恢复连接。' : '正在自动选择可用的直连或中继路径，数据在浏览器与设备之间端到端加密。' }}</p></div>
  </div>
  <p v-else-if="(android || phoneLogin) && initializing && !error" class="phone-connection-status" role="status">
    {{ t(qrEntry || selectedId || boundDeviceId ? 'portal.openingComputer' : 'common.loading') }}
  </p>
  <div v-else-if="qrEntry || (boundDeviceId && !directoryRequested) || initializing" class="connection-message">
    <template v-if="error">
      <p role="alert">{{ appErrorMessage(error) }}</p>
      <a v-if="qrEntry && !boundDeviceId" :href="loginHref">{{ t('account.signIn') }}</a>
    </template>
    <h2 v-else role="status">{{ t(qrEntry || selectedId || boundDeviceId ? 'portal.openingComputer' : 'common.loading') }}</h2>
  </div>
  <PortalDirectory v-else-if="signedIn || coordinatorOffline || (android && directoryRequested)" :busy="busy" :error="error" :devices="devices" :enrollments="enrollments"
    :phone-login="phoneLogin" :can-scan-computer="qrMode === 'scan'" :logout="logout" :logout-account="() => logout('login')"
    :personal-account="personalAccount" :bound-device-id="boundDeviceId" :password-account="passwordAccount" :offline="coordinatorOffline" :manage-pairs="canManagePairs" :signed-in="signedIn" :history-available="!!historyAccess"
    @logout="logoutFromPage" @qr="signInCode" @clear-error="error = ''" @refresh="initialize" @open-history="offlineHistory.show" />
  <PortalWelcome v-else :busy="busy" :error="error" :qr-mode="qrMode" @admin="signInAdmin" @qr="signInCode" @clear-error="error = ''" />
  <PortalDevicePicker v-if="devicePickerOpen && signedIn" v-model:open="devicePickerOpen"
    :current-id="selectedId" :devices="devices" :enrollments="enrollments" :phone-login="phoneLogin"
    :can-scan="qrMode === 'scan'" :busy="devicePickerBusy" :error="devicePickerError" :sign-in-error="error" :signing-in="busy"
    @qr="signInCode" @clear-error="error = ''" />
  <PortalOfflineHistory v-if="historyAccess" v-model:open="historyOpen" :access="historyAccess" />
</template>

<style scoped>
.portal-board { height: 100dvh; display: flex; flex-direction: column; overflow: hidden; background: var(--bg-secondary); color: var(--text-primary); }
.retained-board, .board-content { display: flex; flex: 1; min-height: 0; min-width: 0; flex-direction: column; }
.board-header, .session-login, .mobile-connection-recovery { background: var(--bg-primary); border-bottom: 1px solid var(--border-light); }
.board-header { display: flex; align-items: center; flex: none; flex-wrap: wrap; gap: 8px 14px; min-height: 52px; padding: max(8px, env(safe-area-inset-top)) 16px 8px; font-size: 13px; }
.board-header strong { display: flex; align-items: center; gap: 6px; flex: 1; min-width: 0; overflow-wrap: anywhere; }
.board-header strong img { flex: none; }
.board-header .online { color: var(--accent-green); }
.session-login { display: grid; gap: 8px; max-height: 60dvh; overflow: auto; padding: 12px; font-size: 13px; }
.session-login > * { width: min(100%, 440px); margin-inline: auto; }
.mobile-connection-recovery { display: none; }
.portal-board :deep(.app-shell) { flex: 1; min-height: 0; height: auto; }
.connection-message { width: min(100%, 540px); padding: 24px 16px; margin: clamp(12px, 7vh, 60px) auto 0; overflow: auto; overflow-wrap: anywhere; }
.connection-message h2 { font-size: 22px; margin: 0 0 12px; }
.connection-message a { display: inline-block; margin-inline-start: 8px; text-decoration: underline; }
.phone-connection-status { margin: 0; padding: max(12px, env(safe-area-inset-top)) 16px 12px; color: var(--text-secondary); font-size: 14px; }
@media (max-width: 760px) {
  .portal-board.mounted .board-header, .board-header button, .board-header [role="status"] { display: none; }
  .mobile-connection-recovery { display: flex; align-items: center; gap: 8px; padding: 8px 12px max(8px, env(safe-area-inset-bottom)); font-size: 13px; }
  .mobile-connection-recovery span { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .mobile-connection-recovery button { flex: none; }
}
</style>

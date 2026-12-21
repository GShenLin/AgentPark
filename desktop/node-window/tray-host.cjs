const { Tray, Menu, nativeImage, dialog, shell } = require('electron')
const { TrayChannel } = require('./tray-channel.cjs')
const { trayMenu, validateSnapshot } = require('./tray-menu.cjs')
const { monitorFailure } = require('./restart-monitor.cjs')
const { openWorkspace, refreshWorkspace, setWorkspaceRestartState } = require('./workspace-window.cjs')
const { trayIconPath } = require('./brand.cjs')

const TRAY_ICON_SIZE = 32

function trayIcon(iconPath) {
  const icon = nativeImage.createFromPath(iconPath)
  if (icon.isEmpty()) throw new Error(`Could not load AgentPark icon: ${iconPath}`)
  return icon.resize({ width: TRAY_ICON_SIZE, height: TRAY_ICON_SIZE, quality: 'best' })
}

function startTray(target, onDisconnect, { refreshOnReady = false } = {}) {
  const normalIcon = trayIcon(trayIconPath)
  // Keep the tray slot and its click target while the icon is invisible.
  const hiddenIcon = nativeImage.createFromBitmap(Buffer.alloc(TRAY_ICON_SIZE ** 2 * 4), {
    width: TRAY_ICON_SIZE, height: TRAY_ICON_SIZE,
  })
  const tray = new Tray(normalIcon)
  tray.setToolTip('AgentPark · 正在连接')
  let disposed = false, opening = false
  let unread = 0, working = null, pollFailed = false
  let pollTimer, flashTimer
  let restartTimer, candidate, stopMonitor
  let lastResult = ''
  function connect(launch) {
    const link = new TrayChannel(launch, () => {
      if (!disposed && channel === link && !restartTimer) onDisconnect()
    }, undefined, connected => {
      if (disposed || channel !== link || restartTimer) return
      if (!connected) {
        updateUnread(0)
        working = null
      }
      updateTooltip()
    })
    return link
  }
  let channel = connect(target)

  function finishRestart(state) {
    stopMonitor?.()
    stopMonitor = undefined
    const time = new Date().toLocaleTimeString('zh-CN', { hour12: false })
    lastResult = (state === 'succeeded' ? '重启成功' : '重启失败') + ' · ' + time
    clearTimeout(restartTimer)
    restartTimer = undefined
    candidate?.dispose()
    candidate = undefined
    setWorkspaceRestartState(target.origin, state)
    updateTooltip()
  }

  async function restart() {
    if (disposed || restartTimer) return
    restartTimer = setTimeout(() => {
      finishRestart('failed')
      report(new Error('重启超时，请检查 .runtime 下的重启日志。'))
      if (channel.closed) onDisconnect()
    }, 300000)
    setWorkspaceRestartState(target.origin, 'restarting')
    updateTooltip()
    const original = channel
    try {
      const result = await original.request('restart')
      if (!disposed && original === channel && restartTimer && result.restart_request) {
        stopMonitor = monitorFailure(result.restart_request, error => {
          finishRestart('failed')
          report(error)
          if (channel.closed) onDisconnect()
        })
      }
    } catch (error) {
      // The old process can exit before its acknowledgement reaches us.
      if (disposed || original !== channel || original.closed) return
      finishRestart('failed')
      throw error
    }
  }

  async function takeOver(next) {
    candidate?.dispose()
    const link = candidate = connect(next)
    try {
      await link.ready
      if (disposed || candidate !== link || link.closed) return
      const previous = channel
      channel = link
      candidate = undefined
      target = next
      previous.dispose()
      clearTimeout(pollTimer)
      finishRestart('succeeded')
      void pollUnread()
      await refreshWorkspace(target.origin).catch(report)
      await snapshot()
    } catch (error) {
      if (disposed || (candidate !== link && channel !== link)) return
      console.error('Desktop handoff:', error)
      if (candidate === link) {
        candidate = undefined
        link.dispose()
      }
    }
  }
  const report = error => {
    console.error('Desktop tray:', error)
    if (!disposed) dialog.showErrorBox('AgentPark', error.message)
  }
  const run = operation => { Promise.resolve().then(operation).catch(report) }
  const command = action => () => run(() => channel.request(action))
  const actions = {
    openApp: () => run(async () => {
      await openWorkspace(target.origin)
      if (!disposed && restartTimer) setWorkspaceRestartState(target.origin, 'restarting')
    }),
    newNode: () => run(() => shell.openExternal(`${target.origin}/?desktop_action=new-node`)),
    openNode: node => run(() => channel.request('open-node', { graph_id: node.graph_id, node_id: node.node_id })),
    console: command('console'), restart: () => run(restart), exit: command('exit'),
  }
  function updateTooltip() {
    if (restartTimer) { tray.setToolTip('AgentPark · 重启中'); return }
    if (channel.connected === false) { tray.setToolTip('AgentPark · 正在重新连接'); return }
    const resultText = lastResult ? ' · ' + lastResult : ''
    const workingText = working === null ? '' : ` · Working ${working}`
    const unreadText = unread > 0 ? ` · ${unread} 条未读设备消息` : ''
    tray.setToolTip(`AgentPark · 运行中${workingText}${unreadText}${resultText}`)
  }
  function updateUnread(count) {
    if (unread === count) return
    unread = count
    updateTooltip()
    if (unread > 0 && flashTimer === undefined) {
      let visible = false
      tray.setImage(hiddenIcon)
      flashTimer = setInterval(() => {
        visible = !visible
        tray.setImage(visible ? normalIcon : hiddenIcon)
      }, 600)
    } else if (unread === 0 && flashTimer !== undefined) {
      clearInterval(flashTimer)
      flashTimer = undefined
      tray.setImage(normalIcon)
    }
  }
  async function pollUnread() {
    if (disposed) return
    if (channel.connected === false) { pollTimer = setTimeout(pollUnread, 1200); return }
    const active = channel
    try {
      const state = await active.request('device-chat-unread')
      if (disposed || active !== channel) return
      if (!Number.isSafeInteger(state?.unread) || state.unread < 0) throw new Error('Invalid tray unread count.')
      updateUnread(state.unread)
      pollFailed = false
    } catch (error) {
      if (disposed || active !== channel || restartTimer) return
      if (!pollFailed) console.error('Desktop tray unread:', error)
      pollFailed = true
    } finally {
      if (!disposed && active === channel && !active.closed) pollTimer = setTimeout(pollUnread, 1200)
    }
  }
  async function snapshot() {
    const state = validateSnapshot(await channel.request('snapshot'))
    if (!disposed) {
      working = state.working.length
      updateTooltip()
    }
    return state
  }
  channel.ready.then(async () => {
    if (disposed) return
    if (refreshOnReady) await refreshWorkspace(target.origin).catch(report)
    if (disposed) return
    if (target.openWorkspace) actions.openApp()
    void pollUnread()
    return snapshot()
  }).catch(error => { if (!disposed && !channel.closed) report(error) })
  tray.on('double-click', actions.openApp)
  tray.on('right-click', () => {
    if (restartTimer) {
      tray.popUpContextMenu(Menu.buildFromTemplate([{ label: '重启中', enabled: false }]))
      return
    }
    if (channel.connected === false) {
      tray.popUpContextMenu(Menu.buildFromTemplate([
        { label: '正在连接 AgentPark…', enabled: false },
        { label: '退出托盘', click: onDisconnect },
      ]))
      return
    }
    if (opening) return
    opening = true
    snapshot().then(state => {
      if (disposed) return
      const menu = trayMenu(state, actions)
      if (lastResult) menu.unshift({ label: lastResult, enabled: false })
      tray.popUpContextMenu(Menu.buildFromTemplate(menu))
    }).catch(error => {
      console.error('Desktop tray snapshot:', error)
      if (!disposed) tray.popUpContextMenu(Menu.buildFromTemplate([
        { label: `菜单加载失败：${error.message}`, enabled: false },
        { label: '打开 AgentPark', click: actions.openApp },
        { label: '退出 AgentPark', click: actions.exit },
      ]))
    }).finally(() => { opening = false })
  })
  return {
    get token() { return target.token },
    get restarting() { return !!restartTimer },
    takeOver,

    dispose() {
      disposed = true
      stopMonitor?.()
      clearTimeout(restartTimer)
      candidate?.dispose()
      clearTimeout(pollTimer)
      clearInterval(flashTimer)
      channel.dispose()
      tray.destroy()
    },
  }
}

module.exports = { startTray }

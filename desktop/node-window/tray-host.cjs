const { Tray, Menu, nativeImage, dialog, shell } = require('electron')
const { TrayChannel } = require('./tray-channel.cjs')
const { trayMenu, validateSnapshot } = require('./tray-menu.cjs')
const { openWorkspace } = require('./workspace-window.cjs')
const { trayIconPath } = require('./brand.cjs')

const TRAY_ICON_SIZE = 32

function trayIcon(iconPath) {
  const icon = nativeImage.createFromPath(iconPath)
  if (icon.isEmpty()) throw new Error(`Could not load AgentPark icon: ${iconPath}`)
  return icon.resize({ width: TRAY_ICON_SIZE, height: TRAY_ICON_SIZE, quality: 'best' })
}

function startTray(target, onDisconnect) {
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
  const channel = new TrayChannel(target, () => { if (!disposed) onDisconnect() })
  const report = error => {
    console.error('Desktop tray:', error)
    if (!disposed) dialog.showErrorBox('AgentPark', error.message)
  }
  const run = operation => { Promise.resolve().then(operation).catch(report) }
  const command = action => () => run(() => channel.request(action))
  const actions = {
    openApp: () => run(() => openWorkspace(target.origin)),
    newNode: () => run(() => shell.openExternal(`${target.origin}/?desktop_action=new-node`)),
    openNode: node => run(() => channel.request('open-node', { graph_id: node.graph_id, node_id: node.node_id })),
    console: command('console'), restart: command('restart'), exit: command('exit'),
  }
  function updateTooltip() {
    const workingText = working === null ? '' : ` · Working ${working}`
    const unreadText = unread > 0 ? ` · ${unread} 条未读设备消息` : ''
    tray.setToolTip(`AgentPark · 运行中${workingText}${unreadText}`)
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
    try {
      const state = await channel.request('device-chat-unread')
      if (disposed) return
      if (!Number.isSafeInteger(state?.unread) || state.unread < 0) throw new Error('Invalid tray unread count.')
      updateUnread(state.unread)
      pollFailed = false
    } catch (error) {
      if (!disposed && !pollFailed) console.error('Desktop tray unread:', error)
      pollFailed = true
    } finally {
      if (!disposed) pollTimer = setTimeout(pollUnread, 1200)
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
  channel.ready.then(() => {
    if (disposed) return
    if (target.openWorkspace) actions.openApp()
    void pollUnread()
    return snapshot()
  }).catch(report)
  tray.on('double-click', actions.openApp)
  tray.on('right-click', () => {
    if (opening) return
    opening = true
    snapshot().then(state => {
      if (!disposed) tray.popUpContextMenu(Menu.buildFromTemplate(trayMenu(state, actions)))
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
    token: target.token,
    dispose() {
      disposed = true
      clearTimeout(pollTimer)
      clearInterval(flashTimer)
      channel.dispose()
      tray.destroy()
    },
  }
}

module.exports = { startTray }

const path = require('node:path')

const appIconPath = path.join(__dirname, 'assets', 'agentpark.png')
const trayIconPath = path.join(__dirname, 'assets', 'agentpark-tray.png')
const appUserModelId = 'AgentPark.Desktop'

module.exports = { appIconPath, trayIconPath, appUserModelId }

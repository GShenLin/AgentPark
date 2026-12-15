const fs = require('node:fs/promises')
const path = require('node:path')

// The worker can fail after the original backend has gone offline.
// Only an authenticated new tray channel can signal success.
function monitorFailure(request, failed) {
  if (!/^[0-9a-f]{32}$/.test(request)) throw new Error('Invalid restart request ID.')
  const marker = path.resolve(__dirname, '../../.runtime', 'restart-failed-' + request)
  let stopped = false, timer
  async function check() {
    let pid
    try {
      pid = await fs.readFile(marker, 'utf8')
    } catch (error) {
      if (stopped) return
      if (error.code === 'ENOENT') { timer = setTimeout(check, 750); return }
      failed(error)
      return
    }
    if (!stopped) {
      const log = /^\d+$/.test(pid) ? '.runtime/restart-worker-' + pid + '.log' : '.runtime'
      failed(new Error('重启失败，请查看 ' + log))
    }
  }
  void check()
  return () => { stopped = true; clearTimeout(timer) }
}

module.exports = { monitorFailure }

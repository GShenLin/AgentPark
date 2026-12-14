// Window-local shortcuts: never capture Escape in another application or let
// a held key cascade into closing the next window that receives focus.
function bindEscapeToClose(win) {
  win.webContents.on('before-input-event', (event, input) => {
    if (!win.isFocused() || input.type !== 'keyDown' || input.key !== 'Escape' || input.isAutoRepeat) return
    event.preventDefault()
    win.close()
  })
}

module.exports = { bindEscapeToClose }

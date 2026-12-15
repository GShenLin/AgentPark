const statusEl = document.getElementById('status')
const stepEl = document.getElementById('step')
const stopBtn = document.getElementById('stopBtn')

window.desktopHud.onUpdate(({ text, step }) => {
  statusEl.textContent = text || 'AgentPark 正在控制桌面'
  stepEl.textContent = step || ''
})

stopBtn.addEventListener('click', () => {
  window.desktopHud.stop()
})

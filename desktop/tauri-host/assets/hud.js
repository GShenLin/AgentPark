const pillEl = document.getElementById('pill')
const dotEl = document.getElementById('dot')
const statusEl = document.getElementById('status')
const stepEl = document.getElementById('step')
const pauseBtn = document.getElementById('pauseBtn')
const stopBtn = document.getElementById('stopBtn')

window.desktopHud.onUpdate(({ text, step, paused }) => {
  const isPaused = Boolean(paused)
  pillEl.classList.toggle('paused', isPaused)
  dotEl.classList.toggle('paused', isPaused)
  statusEl.textContent = text || (isPaused ? '已暂停 · 单击 Esc 继续' : 'AgentPark 正在控制桌面')
  stepEl.textContent = step || ''
  pauseBtn.textContent = isPaused ? '继续 (Esc)' : '暂停 (Esc)'
  pauseBtn.classList.toggle('resume', isPaused)
})

pillEl.addEventListener('mousedown', (event) => {
  event.preventDefault()
})

pauseBtn.addEventListener('click', () => {
  Promise.resolve(window.desktopHud.pause()).catch((error) => {
    console.error('Desktop HUD pause command failed:', error)
  })
})

stopBtn.addEventListener('click', () => {
  Promise.resolve(window.desktopHud.stop()).catch((error) => {
    console.error('Desktop HUD stop command failed:', error)
  })
})

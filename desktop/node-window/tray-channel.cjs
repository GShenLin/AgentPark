// Local WebSocket RPC. HTTP requests remain owned by the Python curl transport.
class TrayChannel {
  constructor(target, onDisconnect, Socket = WebSocket, onState = () => {}) {
    this.pending = new Map()
    this.sequence = 0
    this.closed = false
    this.target = target
    this.Socket = Socket
    this.onDisconnect = onDisconnect
    this.onState = onState
    this.connected = false
    this.delay = 500
    this.ready = new Promise((resolve, reject) => {
      this.resolveReady = resolve
      this.rejectReady = reject
    })
    this.connect()
  }

  connect() {
    const socket = this.socket = new this.Socket(`${this.target.origin.replace('http:', 'ws:')}/api/desktop/tray`)
    this.timer = setTimeout(() => this.retry(socket, new Error('AgentPark tray connection timed out.')), 10000)
    socket.addEventListener('open', () => {
      if (socket === this.socket) socket.send(JSON.stringify({ token: this.target.token }))
    })
    socket.addEventListener('message', event => {
      if (socket !== this.socket) return
      try { this.receive(JSON.parse(event.data)) }
      catch (error) { this.retry(socket, error) }
    })
    socket.addEventListener('error', event => {
      this.retry(socket, event?.error ?? new Error(event?.message || 'AgentPark tray connection failed.'))
    })
    socket.addEventListener('close', event => {
      if (socket !== this.socket) return
      const error = new Error(`AgentPark service disconnected (${event?.code}): ${event?.reason || ''}`)
      // Normal shutdown, invalid credentials and Uvicorn shutdown end this session.
      if ([1000, 1001, 1008, 1012].includes(event?.code)) {
        if (event.code === 1008) console.error('Desktop tray authentication rejected:', error)
        this.dispose(error)
        this.onDisconnect()
      } else this.retry(socket, error)
    })
  }

  retry(socket, error) {
    if (socket !== this.socket) return
    this.release(error)
    console.error(`Desktop tray retry in ${this.delay}ms:`, error)
    this.onState(false)
    this.timer = setTimeout(() => this.connect(), this.delay)
    this.delay = Math.min(5000, this.delay * 2)
  }

  receive(message) {
    if (message.ready === true && Object.keys(message).length === 1) {
      clearTimeout(this.timer)
      this.connected = true
      this.delay = 500
      this.resolveReady()
      this.onState(true)
      return
    }
    if (typeof message.id !== 'string' || typeof message.ok !== 'boolean') throw new Error('Invalid tray response.')
    const pending = this.pending.get(message.id)
    if (!pending) throw new Error('Unexpected tray response ID.')
    this.pending.delete(message.id)
    clearTimeout(pending.timer)
    if (message.ok) pending.resolve(message.result)
    else if (typeof message.error === 'string') pending.reject(new Error(message.error))
    else pending.reject(new Error('Invalid tray error response.'))
  }

  async request(action, fields = {}) {
    if (!this.connected) throw new Error('AgentPark service disconnected.')
    const id = String(++this.sequence)
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        reject(new Error(`AgentPark tray command timed out: ${action}`))
      }, 40000)
      this.pending.set(id, { resolve, reject, timer })
      this.socket.send(JSON.stringify({ id, action, ...fields }))
    })
  }

  release(error) {
    clearTimeout(this.timer)
    this.connected = false
    const socket = this.socket
    this.socket = undefined
    for (const pending of this.pending.values()) { clearTimeout(pending.timer); pending.reject(error) }
    this.pending.clear()
    socket?.close()
  }

  dispose(error = new Error('Tray closed.')) {
    this.closed = true
    this.rejectReady(error)
    this.release(error)
  }
}

module.exports = { TrayChannel }

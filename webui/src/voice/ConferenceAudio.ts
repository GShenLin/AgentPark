import { captureVoiceMicrophone, microphoneDiagnostic } from './voiceMicrophone'
import type { DesktopEchoAudio } from './DesktopEchoAudio'

// Each outgoing stream is microphone + every remote speaker except its owner.
// Audio routing has no turn scheduler: participants can speak and work concurrently.
export class ConferenceAudio {
  private readonly context: AudioContext
  private readonly desktop: boolean
  private echo?: DesktopEchoAudio
  private uplink?: AudioNode
  private microphone?: MediaStream
  private micSource?: MediaStreamAudioSourceNode
  private readonly inputs = new Map<string, MediaStreamAudioDestinationNode>()
  private readonly speakers = new Map<string, MediaStreamAudioSourceNode>()
  private closed = false

  constructor() {
    this.desktop = typeof window !== 'undefined' && !!(window.agentParkWorkspaceWindow || window.agentParkNodeWindow)
    this.context = new AudioContext(this.desktop ? { sampleRate: 16000, latencyHint: 'interactive' } : undefined)
  }

  async open(onMicrophoneEnded: () => void) {
    // Resume synchronously from the start button's user gesture, including on mobile.
    const resume = this.context.resume()
    const capture = captureVoiceMicrophone().then(stream => {
      if (this.closed) { stream.getTracks().forEach(track => track.stop()); return }
      this.microphone = stream
      this.micSource = this.context.createMediaStreamSource(stream)
      stream.getAudioTracks().forEach(track => { track.onended = onMicrophoneEnded })
    })
    await Promise.all([resume, capture])
    if (this.closed || !this.micSource) throw new Error('通话已结束。')
    this.uplink = this.micSource
    if (this.desktop) {
      const { DesktopEchoAudio } = await import('./DesktopEchoAudio')
      const echo = await DesktopEchoAudio.open(this.context)
      if (this.closed) { echo.close(); throw new Error('通话已结束。') }
      this.echo = echo
      this.micSource.connect(echo.input, 0, 0)
      this.uplink = echo.clean
    }
  }

  input(id: string): MediaStream {
    if (this.closed || !this.uplink) throw new Error('会议麦克风尚未就绪。')
    if (this.inputs.has(id)) throw new Error('智能体已加入通话。')
    const destination = this.context.createMediaStreamDestination()
    this.inputs.set(id, destination)
    this.uplink.connect(destination)
    for (const [speaker, source] of this.speakers) if (speaker !== id) source.connect(destination)
    return destination.stream
  }

  receive(id: string, stream: MediaStream) {
    if (this.closed || !this.inputs.has(id)) throw new Error('智能体已离开通话。')
    this.removeSpeaker(id)
    const source = this.context.createMediaStreamSource(stream)
    this.echo?.receive(id, source)
    for (const [listener, destination] of this.inputs) if (listener !== id) source.connect(destination)
    this.speakers.set(id, source)
  }

  muteMicrophone(muted: boolean) {
    this.microphone?.getAudioTracks().forEach(track => { track.enabled = !muted })
  }

  microphoneDiagnostic() {
    if (!this.microphone) throw new Error('会议麦克风尚未就绪。')
    return microphoneDiagnostic(this.microphone, this.echo ? 'dtln-aec-128' : undefined)
  }

  setPlaybackMuted(id: string, renderer: HTMLAudioElement, muted: boolean) {
    renderer.muted = muted
    this.echo?.mute(id, muted)
  }

  private removeSpeaker(id: string) {
    const speaker = this.speakers.get(id)
    if (!speaker) return
    speaker.disconnect()
    this.echo?.leave(id)
    this.speakers.delete(id)
  }

  leave(id: string) {
    this.removeSpeaker(id)
    const destination = this.inputs.get(id)
    if (!destination) return
    this.uplink?.disconnect(destination)
    for (const [speaker, source] of this.speakers) if (speaker !== id) source.disconnect(destination)
    destination.stream.getTracks().forEach(track => track.stop())
    destination.disconnect(); this.inputs.delete(id)
  }

  async close() {
    if (this.closed) return
    this.closed = true
    for (const id of [...this.inputs.keys()]) this.leave(id)
    this.micSource?.disconnect()
    this.echo?.close()
    this.microphone?.getTracks().forEach(track => { track.onended = null; track.stop() })
    await this.context.close()
  }
}

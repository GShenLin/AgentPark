import { createDtlnAecProcessorNode, loadAecModel, setup } from '@sapphi-red/dtln-web'

const assets = '/assets/dtln-aec-0.1.4/'
let loading: Promise<void> | undefined

/** DTLN channel 0 is the continuously captured mic. Channel 1 is the
 * sum of remote tracks actually heard locally, after per-node mute. */
export class DesktopEchoAudio {
  readonly input: ChannelMergerNode
  readonly clean: ScriptProcessorNode
  private readonly speakers = new Map<string, GainNode>()

  private constructor(context: AudioContext) {
    this.input = context.createChannelMerger(2)
    this.clean = createDtlnAecProcessorNode(context)
    this.input.connect(this.clean)
  }

  static async open(context: AudioContext) {
    // Model weights are shared. Each room gets its own recurrent state.
    loading ??= setup(assets).then(() => loadAecModel({ path: assets, units: 128 }))
      .catch(error => { loading = undefined; throw error })
    await loading
    return new DesktopEchoAudio(context)
  }

  receive(id: string, source: MediaStreamAudioSourceNode) {
    const speaker = source.context.createGain()
    source.connect(speaker).connect(this.input, 0, 1)
    this.speakers.set(id, speaker)
  }

  mute(id: string, muted: boolean) {
    const speaker = this.speakers.get(id)
    if (speaker) speaker.gain.value = muted ? 0 : 1
  }

  leave(id: string) {
    this.speakers.get(id)?.disconnect()
    this.speakers.delete(id)
  }

  close() {
    this.input.disconnect()
    this.clean.disconnect()
  }
}

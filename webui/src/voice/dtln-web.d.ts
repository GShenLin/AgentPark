// Match the API used by DesktopEchoAudio in @sapphi-red/dtln-web 0.1.4.
declare module '@sapphi-red/dtln-web' {
  export function setup(tfliteWasmPath: string): Promise<void>

  export function loadAecModel(options: {
    path: string
    units?: 128 | 256 | 512
    quant?: 'dynamic' | 'f16'
  }): Promise<void>

  export function createDtlnAecProcessorNode(context: BaseAudioContext): ScriptProcessorNode
}

// Prefer the WebRTC playout reference on devices that expose a selectable AEC
// mode. The basic constraint also enables AEC on boolean-only implementations.
export function captureVoiceMicrophone(): Promise<MediaStream> {
  return navigator.mediaDevices.getUserMedia({ audio: {
    echoCancellation: true,
    advanced: [{
      // @ts-expect-error lib.dom currently only declares the boolean AEC modes.
      echoCancellation: { exact: 'remote-only' },
    }],
    noiseSuppression: true,
    autoGainControl: false,
  } })
}

export function microphoneDiagnostic(stream: MediaStream, desktopProcessor?: string): string {
  const [track] = stream.getAudioTracks()
  if (!track) throw new Error('无法读取通话麦克风的音轨设置。')
  const { echoCancellation, noiseSuppression, autoGainControl } = track.getSettings()
  return JSON.stringify({ echoCancellation, noiseSuppression, autoGainControl, desktopProcessor })
}

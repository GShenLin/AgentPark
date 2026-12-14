export const qrCaptureConstraints = {
  facingMode: { ideal: 'environment' },
  width: { ideal: 1600 },
  height: { ideal: 1200 },
  aspectRatio: { ideal: 4 / 3 },
  resizeMode: { ideal: 'none' },
} satisfies MediaTrackConstraints & { resizeMode: ConstrainDOMString }

type FocusConstraints = MediaTrackConstraintSet & { focusMode: 'continuous' }
type FocusCapabilities = MediaTrackCapabilities & { focusMode?: string[] }

export async function preferContinuousQrFocus(track: MediaStreamTrack) {
  const capabilities = track.getCapabilities?.() as FocusCapabilities | undefined
  if (!capabilities?.focusMode?.includes('continuous')) return
  const current = track.getConstraints()
  const focus: FocusConstraints = { focusMode: 'continuous' }
  try {
    await track.applyConstraints({ ...current, advanced: [...(current.advanced ?? []), focus] })
  } catch (cause) {
    // The browser may reject optional autofocus after advertising the capability.
    if (!(cause instanceof DOMException) || cause.name !== 'OverconstrainedError') throw cause
    console.debug('Continuous focus unavailable on the active QR camera', cause)
  }
}

export const completionSoundModes = ['mute', 'unfocused', 'always'] as const
export type CompletionSoundMode = typeof completionSoundModes[number]

export function readCompletionSoundMode(value: unknown): CompletionSoundMode {
  if (value === undefined) return 'always'
  if (!completionSoundModes.some(mode => mode === value)) throw new Error('Invalid completion sound mode')
  return value as CompletionSoundMode
}

export function readCompletionPopupEnabled(value: unknown): boolean {
  if (value === undefined) return true
  if (typeof value !== 'boolean') throw new Error('Invalid completion popup setting')
  return value
}

export function shouldPlayCompletionSound(mode: CompletionSoundMode, focused: boolean): boolean {
  return mode === 'always' || mode === 'unfocused' && !focused
}

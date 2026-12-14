import classic from '../../theme/default/theme.json'
import noirGold from '../../theme/noir-gold/theme.json'

export const mobileSkinChoices = ['computer', 'default', 'noir-gold'] as const
export type MobileSkinChoice = typeof mobileSkinChoices[number]

const presets = { default: classic, 'noir-gold': noirGold }

export function mobileSkinTheme(choice: MobileSkinChoice) {
  if (choice === 'computer') return undefined
  return { data: presets[choice], active_preset_id: choice }
}

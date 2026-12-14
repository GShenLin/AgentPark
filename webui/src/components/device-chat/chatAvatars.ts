import type { ChatAvatar } from '../../deviceChatApi'

// The stored IDs are also used by peer devices when syncing profiles.
export const chatAvatars: Record<ChatAvatar, string> = {
  device: '0% 0%',
  fox: '50% 0%',
  cat: '100% 0%',
  owl: '0% 50%',
  panda: '50% 50%',
  orbit: '100% 50%',
  leaf: '0% 100%',
  wave: '50% 100%',
}

export function randomChatAvatar(current: ChatAvatar): ChatAvatar {
  const choices = (Object.keys(chatAvatars) as ChatAvatar[]).filter(avatar => avatar !== current)
  return choices[Math.floor(Math.random() * choices.length)]!
}

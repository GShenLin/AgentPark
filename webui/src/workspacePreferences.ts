import { reactive, readonly } from 'vue'
import { mobileSkinChoices, type MobileSkinChoice } from './mobileSkin'

export const chatFontSizes = ['small', 'standard', 'large'] as const
export const queueSendModes = ['queue', 'wait'] as const
export const progressDisplayModes = ['collapsed', 'expanded', 'answers'] as const

type WorkspacePreferences = {
  fontSize: typeof chatFontSizes[number]
  queueSend: typeof queueSendModes[number]
  progress: typeof progressDisplayModes[number]
  voiceEntry: boolean
  startVoiceMuted: boolean
  mobileSkin: MobileSkinChoice
}

const storageKey = 'agentpark.workspace.preferences'
const defaults: WorkspacePreferences = {
  fontSize: 'standard', queueSend: 'queue', progress: 'collapsed', voiceEntry: true, startVoiceMuted: false, mobileSkin: 'computer',
}
const state = reactive({ ...defaults })
export const workspacePreferences = readonly(state)

function apply(preferences: WorkspacePreferences) {
  Object.assign(state, preferences)
  document.documentElement.dataset.chatFontSize = preferences.fontSize
}

function readPreferences(raw: string | null): WorkspacePreferences {
  if (!raw) return { ...defaults }
  const stored: Partial<WorkspacePreferences> | null = JSON.parse(raw)
  if (!stored) return { ...defaults }
  return {
    mobileSkin: mobileSkinChoices.find(skin => skin === stored.mobileSkin) ?? defaults.mobileSkin,
    fontSize: chatFontSizes.find(size => size === stored.fontSize) ?? defaults.fontSize,
    queueSend: queueSendModes.find(mode => mode === stored.queueSend) ?? defaults.queueSend,
    progress: progressDisplayModes.find(mode => mode === stored.progress) ?? defaults.progress,
    voiceEntry: typeof stored.voiceEntry === 'boolean' ? stored.voiceEntry : defaults.voiceEntry,
    startVoiceMuted: typeof stored.startVoiceMuted === 'boolean' ? stored.startVoiceMuted : defaults.startVoiceMuted,
  }
}

export function initializeWorkspacePreferences() {
  function load(raw: () => string | null) {
    try {
      apply(readPreferences(raw()))
    } catch (cause) {
      console.warn('Could not read workspace preferences.', cause)
    }
  }
  load(() => window.localStorage.getItem(storageKey))
  window.addEventListener('storage', event => {
    if (event.key === storageKey) load(() => event.newValue)
  })
}

export function updateWorkspacePreferences(changes: Partial<WorkspacePreferences>) {
  const next = { ...state, ...changes }
  window.localStorage.setItem(storageKey, JSON.stringify(next))
  apply(next)
}

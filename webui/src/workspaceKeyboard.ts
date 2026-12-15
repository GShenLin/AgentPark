import type { WorkspaceNodeTarget } from './workspaceNodeLink'

declare global {
  interface Window {
    agentParkWorkspaceWindow?: {
      close(): void
      onRestartChanged?(listener: (state: 'idle' | 'restarting' | 'succeeded' | 'failed') => void): () => void
      setCaptionTone?(tone: 'light' | 'dark'): void
      onNodeRequested?(listener: (target: WorkspaceNodeTarget) => void): () => void
    }
  }
}

export type WorkspaceEscapeAction = 'settings-back' | 'close-window' | null

export type WorkspaceEscapeState = {
  activeView: 'board' | 'settings'
  hasBlockingDialog: boolean
  isDesktopWindow: boolean
}

export function resolveWorkspaceEscapeAction(
  event: Pick<KeyboardEvent, 'key' | 'defaultPrevented' | 'repeat' | 'isComposing'>,
  state: WorkspaceEscapeState,
): WorkspaceEscapeAction {
  if (event.key !== 'Escape' || event.defaultPrevented || event.repeat || event.isComposing || state.hasBlockingDialog) return null
  if (state.activeView === 'settings') return 'settings-back'
  if (state.isDesktopWindow) return 'close-window'
  return null
}

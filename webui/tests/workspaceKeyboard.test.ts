import { describe, expect, it } from 'vitest'
import { resolveWorkspaceEscapeAction } from '../src/workspaceKeyboard'

function escape(defaultPrevented = false) {
  return { key: 'Escape', defaultPrevented, repeat: false, isComposing: false }
}

describe('workspace Escape routing', () => {
  it('returns from settings to the board', () => {
    expect(resolveWorkspaceEscapeAction(escape(), {
      activeView: 'settings',
      hasBlockingDialog: false,
      isDesktopWindow: true,
    })).toBe('settings-back')
  })

  it('keeps an inner control or modal in charge of Escape', () => {
    expect(resolveWorkspaceEscapeAction(escape(true), {
      activeView: 'settings',
      hasBlockingDialog: false,
      isDesktopWindow: true,
    })).toBeNull()
    expect(resolveWorkspaceEscapeAction(escape(), {
      activeView: 'settings',
      hasBlockingDialog: true,
      isDesktopWindow: true,
    })).toBeNull()
  })

  it('leaves conversation dismissal to the shared dialog lifecycle', () => {
    expect(resolveWorkspaceEscapeAction(escape(), {
      activeView: 'board',
      hasBlockingDialog: false,
      isDesktopWindow: false,
    })).toBeNull()
  })
})

describe('desktop workspace Escape routing', () => {
  const desktop = { activeView: 'board' as const, hasBlockingDialog: false, isDesktopWindow: true }
  it('closes only the unobstructed desktop board', () => {
    expect(resolveWorkspaceEscapeAction(escape(), desktop)).toBe('close-window')
    expect(resolveWorkspaceEscapeAction(escape(), { ...desktop, hasBlockingDialog: true })).toBeNull()
    expect(resolveWorkspaceEscapeAction(escape(true), desktop)).toBeNull()
  })
  it('ignores held Escape and input-method composition', () => {
    expect(resolveWorkspaceEscapeAction({ ...escape(), repeat: true }, desktop)).toBeNull()
    expect(resolveWorkspaceEscapeAction({ ...escape(), isComposing: true }, desktop)).toBeNull()
    expect(resolveWorkspaceEscapeAction({ ...escape(), key: 'Enter' }, desktop)).toBeNull()
  })
})

// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest'
import { createApp, h, nextTick, provide, ref, Teleport } from 'vue'
import { createWorkspaceVoice, workspaceVoiceKey } from '../src/voice/workspaceVoice'
import { createVoiceRoom } from '../src/voice/useVoiceRoom'
import WorkspaceVoiceHost from '../src/voice/WorkspaceVoiceHost.vue'
import VoicePanelOutlet from '../src/voice/VoicePanelOutlet.vue'
import WorkspaceSidePane from '../src/components/WorkspaceSidePane.vue'

const cleanup: Array<() => void> = []
afterEach(() => {
  cleanup.splice(0).forEach(fn => fn())
  localStorage.removeItem('agentpark:voice-side-width')
  localStorage.removeItem('agentpark:selection-side-chat-width')
})

it('moves the same call between the workspace, conversation and phone without hanging up', async () => {
  const root = document.createElement('div')
  const voice = createWorkspaceVoice()
  const room = createVoiceRoom()
  room.active.value = true
  const stop = vi.spyOn(room, 'stop')
  voice.sessions.push({ nodeId: 'Agent', graphId: 'default', room, id: 1 })
  voice.expanded.value = true
  const desktop = ref(true), dialog = ref(false)
  const app = createApp({ setup() {
    provide(workspaceVoiceKey, voice)
    return () => h('main', [
      desktop.value ? h('section', { class: 'main' }, [h(VoicePanelOutlet)]) : null,
      dialog.value ? h('section', { class: 'dialog' }, [h(VoicePanelOutlet, { conversation: true })]) : null,
      h(Teleport, { to: voice.panelTarget.value ?? 'body', disabled: !voice.panelTarget.value }, [h(WorkspaceVoiceHost)]),
    ])
  } })
  app.mount(root)
  cleanup.push(() => app.unmount())
  await nextTick()
  const call = root.querySelector('.main .node-voice-call')
  expect(call).not.toBeNull()
  const toggle = root.querySelector<HTMLButtonElement>('.voice-toggle')!
  toggle.click()
  await nextTick()
  expect(toggle.getAttribute('aria-expanded')).toBe('false')
  expect(root.querySelector('.workspace-voice.is-collapsed .node-voice-call')).toBe(call)
  toggle.click()
  dialog.value = true
  await nextTick()
  expect(root.querySelector('.dialog .node-voice-call')).toBe(call)
  dialog.value = false
  await nextTick()
  expect(root.querySelector('.main .node-voice-call')).toBe(call)
  desktop.value = false
  await nextTick()
  expect(root.querySelector('main > .workspace-voice .node-voice-call')).toBe(call)
  desktop.value = true
  await nextTick()
  expect(root.querySelector('.main .node-voice-call')).toBe(call)
  expect(stop).not.toHaveBeenCalled()
  expect(voice.status('default', 'Agent')).toBe('connecting')
})

it('allows the chat and voice panes to remember independent sizes', async () => {
  const root = document.createElement('div')
  const app = createApp({ render: () => h('main', ['voice-side', 'selection-side-chat'].map(name =>
    h(WorkspaceSidePane, { storageKey: 'agentpark:' + name + '-width', resizeLabel: name }))) })
  app.mount(root)
  cleanup.push(() => app.unmount())
  const [voice, chat] = root.querySelectorAll<HTMLElement>('[role=separator]')
  voice!.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft' }))
  await nextTick()
  expect(voice!.getAttribute('aria-valuenow')).toBe('440')
  expect(localStorage.getItem('agentpark:voice-side-width')).toBe('440')
  expect(chat!.getAttribute('aria-valuenow')).toBe('420')
  expect(localStorage.getItem('agentpark:selection-side-chat-width')).toBeNull()
})

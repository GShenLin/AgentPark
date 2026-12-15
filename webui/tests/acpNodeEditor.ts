import { afterEach, vi } from 'vitest'
import { createApp, h, ref, type App } from 'vue'
import type { AcpConfig, AcpField } from '../src/harnessApi'
import AcpConfigFields from '../src/components/agent-board/AcpConfigFields.vue'

export const cfg = (target = 'runtime-a', selections = {}): AcpConfig => ({target, selections})
export const options = (...values: string[]) => values.map(value => ({value, label: `Label ${value}`}))
export function field(id: string, current: string, ...choices: string[]): AcpField {
  return {id, label: id, current, options: options(...choices)}
}
export function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(r => { resolve = r })
  return {promise, resolve}
}
let app: App | undefined
export function mountApp(a: App) {
  app = a
  document.body.innerHTML = '<div id="app"><div id="mount"></div></div>'
  app.mount('#mount')
}
export function unmountApp() {
  app?.unmount()
  app = undefined
  document.body.innerHTML = ''
}
afterEach(() => { unmountApp(); vi.resetAllMocks() })
export const selects = () => [...document.querySelectorAll<HTMLSelectElement>('.acp-fields select')]
export const values = () => selects().map(s => s.value)
export function choose(i: number, v: string) {
  const s = selects()[i]; s.value = v; s.dispatchEvent(new Event('change', {bubbles:true}))
}
export function mountEditor(start: AcpConfig) {
  const value = ref(start), ready = vi.fn(), change = vi.fn((v: AcpConfig) => {value.value = v})
  mountApp(createApp({render: () => h(AcpConfigFields, {value:value.value, onReady:ready, onChange:change})}))
  return {value,ready,change}
}

export function openTargets(pointerType = 'mouse') {
  selects()[0].dispatchEvent(new PointerEvent('pointerdown', {bubbles:true, pointerType, button:0}))
}
export const scanning = () => document.querySelector('.acp-fields')?.getAttribute('aria-busy') === 'true'
export const nativeTarget = {value:'agentpark', label:'AgentPark Agent', status:'ready' as const, error:''}

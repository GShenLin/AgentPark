import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createRenderer, defineComponent, h, type VNode } from 'vue'
import InteractionWindowWorkspace from '../src/InteractionWindowWorkspace.vue'
import type { UserInteractionRequest } from '../src/apiTypes'
import { subscribeAppEvents } from '../src/composables/useAppEventStream'
import { getUserInteraction, submitUserInteraction } from '../src/userInteractionApi'

vi.mock('../src/api', () => ({ getActiveApiBase: () => 'http://localhost' }))
vi.mock('../src/userInteractionApi', () => ({ getUserInteraction: vi.fn(), submitUserInteraction: vi.fn() }))
vi.mock('../src/composables/useAppEventStream', () => ({ subscribeAppEvents: vi.fn(() => vi.fn()) }))
vi.mock('../src/components/UserInteractionForm.vue', () => ({
  default: defineComponent({
    props: { error: String, submitting: Boolean },
    emits: ['submit'],
    setup: (props, { emit }) => () => h('button', {
      disabled: props.submitting,
      onClick: () => emit('submit', { values: { answer: 'yes' } }, 'request'),
    }, props.error || 'Submit'),
  }),
}))

type Element = { tag: string; text: string; children: Element[]; parent: Element | null; click?: () => void }
const element = (tag: string, text = ''): Element => ({ tag, text, children: [], parent: null })
function remove(node: Element) {
  if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
  node.parent = null
}
const renderer = createRenderer<Element, Element>({
  createElement: tag => element(tag), createText: text => element('#text', text), createComment: () => element('#comment'),
  setText: (node, text) => { node.text = text }, setElementText: (node, text) => { node.text = text; node.children = [] },
  patchProp: (node, key, _old, value) => { if (key === 'onClick') node.click = value },
  parentNode: node => node.parent, nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] || null,
  insert(node, parent, anchor) {
    remove(node)
    parent.children.splice(anchor ? parent.children.indexOf(anchor) : parent.children.length, 0, node)
    node.parent = parent
  },
  remove,
})

const host = { target: { requestId: 'request' }, ready: vi.fn(), close: vi.fn(), setMode: vi.fn(), fail: vi.fn() }
const storage = { removeItem: vi.fn() }
const pending: UserInteractionRequest = { id: 'request', status: 'pending', schema: { title: 'Question', fields: [] } }
const submitted: UserInteractionRequest = { ...pending, status: 'submitted' }
const walk = (root: Element): Element[] => [root, ...root.children.flatMap(walk)]
let unmount: (() => void) | undefined

beforeEach(() => {
  vi.resetAllMocks()
  vi.stubGlobal('window', { agentParkNodeWindow: host })
  vi.stubGlobal('document', { documentElement: { classList: { add: vi.fn(), remove: vi.fn() } } })
  vi.stubGlobal('localStorage', storage)
  vi.mocked(getUserInteraction).mockResolvedValue(pending)
})
afterEach(() => { unmount?.(); vi.unstubAllGlobals() })

async function mount() {
  const root = element('root')
  const app = renderer.createApp({ render: (): VNode => h(InteractionWindowWorkspace) })
  app.mount(root)
  unmount = () => app.unmount()
  await vi.waitFor(() => expect(host.ready).toHaveBeenCalledOnce())
  return root
}

test('closes only after submission succeeds and clears the draft without a confirmation screen', async () => {
  let finish!: (value: { ok: boolean; request: UserInteractionRequest }) => void
  vi.mocked(submitUserInteraction).mockImplementation(() => new Promise(resolve => { finish = resolve }))
  const root = await mount()
  walk(root).find(node => node.text === 'Submit')!.click!()
  expect(submitUserInteraction).toHaveBeenCalledExactlyOnceWith('request', { values: { answer: 'yes' } }, 'submitted')
  expect(host.close).not.toHaveBeenCalled()
  finish({ ok: true, request: submitted })
  await vi.waitFor(() => expect(host.close).toHaveBeenCalledOnce())
  expect(storage.removeItem).toHaveBeenCalledExactlyOnceWith('agentpark:interaction:http://localhost:request')
  expect(walk(root).some(node => node.tag === 'main')).toBe(false)
})

test('closes once if the server event confirms submission before the POST returns', async () => {
  let finish!: (value: { ok: boolean; request: UserInteractionRequest }) => void
  vi.mocked(submitUserInteraction).mockImplementation(() => new Promise(resolve => { finish = resolve }))
  const root = await mount()
  walk(root).find(node => node.text === 'Submit')!.click!()
  vi.mocked(getUserInteraction).mockResolvedValueOnce(submitted)
  vi.mocked(subscribeAppEvents).mock.calls[0]![0]({ event: 'user_interaction_submitted' })
  await vi.waitFor(() => expect(host.close).toHaveBeenCalledOnce())
  finish({ ok: true, request: submitted })
  await Promise.resolve()
  expect(host.close).toHaveBeenCalledOnce()
  expect(storage.removeItem).toHaveBeenCalledOnce()
})

test('keeps the form and its draft when submission fails and the request is still pending', async () => {
  vi.mocked(submitUserInteraction).mockRejectedValueOnce(new Error('Submission rejected'))
  const root = await mount()
  walk(root).find(node => node.text === 'Submit')!.click!()
  await vi.waitFor(() => expect(walk(root).some(node => node.text === 'Submission rejected')).toBe(true))
  expect(host.close).not.toHaveBeenCalled()
  expect(storage.removeItem).not.toHaveBeenCalled()
})

test('acknowledges launch before closing a window whose request was already submitted', async () => {
  vi.mocked(getUserInteraction).mockResolvedValueOnce(submitted)
  const root = await mount()
  await vi.waitFor(() => expect(host.close).toHaveBeenCalledOnce())
  expect(host.ready.mock.invocationCallOrder[0]).toBeLessThan(host.close.mock.invocationCallOrder[0]!)
  expect(walk(root).some(node => node.tag === 'main')).toBe(false)
})

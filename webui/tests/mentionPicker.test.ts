import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createRenderer, h, nextTick, ref } from 'vue'
import MentionPicker from '../src/components/MentionPicker.vue'
import { listNodeSkillChoices } from '../src/skillMentions'
import { fileMentionText, listNodeFileChoices, type FileSearchResult } from '../src/fileMentions'

vi.mock('../src/i18n', async original => ({ ...await original<typeof import('../src/i18n')>(), t: (key: string) => key }))
vi.mock('../src/skillMentions', async original => ({
  ...await original<typeof import('../src/skillMentions')>(), listNodeSkillChoices: vi.fn(),
}))
vi.mock('../src/fileMentions', async original => ({
  ...await original<typeof import('../src/fileMentions')>(), listNodeFileChoices: vi.fn(),
}))

type Element = { type: string; children: Element[]; parent: Element | null; props: Record<string, any>; text: string }
const element = (type: string): Element => ({ type, children: [], parent: null, props: {}, text: '' })
let popup: Element
const renderer = createRenderer<Element, Element>({
  createElement: element, createText: text => ({ ...element('#text'), text }), createComment: () => element('#comment'),
  setText: (node, text) => { node.text = text }, setElementText: (node, text) => { node.text = text; node.children = [] },
  parentNode: node => node.parent, nextSibling: node => node.parent?.children[node.parent.children.indexOf(node) + 1] || null,
  patchProp: (node, key, _old, value) => { node.props[key] = value },
  querySelector: selector => selector === 'body' ? popup : null,
  insert(node, parent, anchor) {
    if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1)
    const offset = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(offset < 0 ? parent.children.length : offset, 0, node); node.parent = parent
  },
  remove(node) { if (node.parent) node.parent.children.splice(node.parent.children.indexOf(node), 1); node.parent = null },
})
const disposers: (() => void)[] = []
const walk = (node: Element): Element[] => [node, ...node.children.flatMap(walk)]
const target = { graphId: 'g', nodeId: 'agent', sessionId: 'default' }
const emptyResult: FileSearchResult = { root: '/work', files: [], indexing: false, truncated: false, indexed_count: 0, error: null }
const result = (name: string): FileSearchResult => ({ ...emptyResult, indexed_count: 1,
  files: [{ name, relative_path: `src/${name}`, path: `/work/src/${name}` }] })

class Textarea {
  value = ''
  selectionStart = 0
  selectionEnd = 0
  focus = vi.fn()
  setSelectionRange = vi.fn()
  setRangeText(text: string, start: number, end: number) { this.value = this.value.slice(0, start) + text + this.value.slice(end) }
  dispatchEvent = vi.fn()
  getBoundingClientRect() { return { width: 300, left: 10, top: 600 } }
}

beforeEach(() => {
  vi.useFakeTimers()
  popup = element('body')
  vi.mocked(listNodeFileChoices).mockReset().mockResolvedValue(emptyResult)
  vi.mocked(listNodeSkillChoices).mockReset().mockResolvedValue([])
  vi.stubGlobal('HTMLTextAreaElement', Textarea)
  vi.stubGlobal('InputEvent', class { constructor(public type: string, public options: object) {} })
  vi.stubGlobal('document', { getElementById: vi.fn() })
  vi.stubGlobal('window', { innerWidth: 900, innerHeight: 700 })
})
afterEach(() => {
  disposers.splice(0).forEach(dispose => dispose())
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function mount(initial: string) {
  const root = element('root')
  const text = ref(initial), skills = ref<string[]>([]), disabled = ref(false), currentTarget = ref(target)
  const app = renderer.createApp({ render: () => h(MentionPicker, {
    text: text.value, skills: skills.value, target: currentTarget.value, disabled: disabled.value,
    'onUpdate:text': (value: string) => { text.value = value },
    'onUpdate:skills': (value: string[]) => { skills.value = value },
  }, { default: attrs => h('textarea', attrs) }) })
  app.mount(root); disposers.push(() => app.unmount())
  const wrapper = walk(root).find(node => node.props.class === 'skill-input')!
  const textarea = new Textarea()
  function input(value = text.value) {
    text.value = textarea.value = value
    textarea.selectionStart = textarea.selectionEnd = value.length
    wrapper.props.onInput({ target: textarea })
  }
  function key(key: string) {
    const event = { target: textarea, key, preventDefault: vi.fn(), stopPropagation: vi.fn() }
    wrapper.props.onKeydownCapture(event)
    return event
  }
  return { text, skills, input, key, textarea, wrapper, disabled, currentTarget }
}
const options = () => walk(popup).filter(node => node.props.role === 'option')

test('typing @ filters skills and Enter selects an available reference without sending', async () => {
  vi.mocked(listNodeSkillChoices).mockResolvedValue([
    { reference: 'knowledge', name: 'Knowledge', description: 'Workspace libraries', source: 'project', unavailable: 'knowledge_required' },
    { reference: 'work/review', name: 'Review', description: 'Read code', source: 'node_workspace' },
    { reference: 'other', name: 'Other', description: 'Write', source: 'user' },
  ])
  const ui = mount('Review @wor')
  ui.input()
  await nextTick(); await nextTick()
  expect(listNodeSkillChoices).toHaveBeenLastCalledWith(target, expect.any(AbortSignal))
  expect(options()).toHaveLength(2)
  expect(options()[0]!.props.disabled).toBe(true)
  expect(walk(options()[1]!).map(node => node.text)).toContain('skillMention.nodeWorkspace')
  expect(ui.key('Enter').stopPropagation).toHaveBeenCalled()
  await nextTick()
  expect(ui.skills.value).toEqual(['work/review'])
  expect(ui.text.value).toBe('Review ')
  expect(options()).toHaveLength(0)
})

test('coalesces typing and inserts a selected absolute file reference into the draft', async () => {
  vi.mocked(listNodeFileChoices).mockResolvedValue(result('main.ts'))
  const ui = mount('@m')
  ui.input(); ui.input('@ma'); ui.input('@main')
  expect(ui.key('Enter').preventDefault).toHaveBeenCalled()
  await vi.advanceTimersByTimeAsync(79)
  expect(listNodeFileChoices).not.toHaveBeenCalled()
  await vi.advanceTimersByTimeAsync(1)
  expect(listNodeFileChoices).toHaveBeenCalledExactlyOnceWith(target, 'main', expect.any(AbortSignal))
  expect(options()).toHaveLength(1)
  expect(ui.key('Tab').stopPropagation).toHaveBeenCalled()
  await nextTick()
  expect(ui.text.value).toBe(fileMentionText('/work/src/main.ts'))
  expect(ui.skills.value).toEqual([])
  expect(ui.textarea.setSelectionRange).toHaveBeenCalledWith(ui.text.value.length, ui.text.value.length)
})

test('cancels obsolete requests and ignores responses even when a server completes after cancellation', async () => {
  let finish!: (value: FileSearchResult) => void
  vi.mocked(listNodeFileChoices).mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
  const ui = mount('@old')
  ui.input()
  await vi.advanceTimersByTimeAsync(80)
  const oldSignal = vi.mocked(listNodeFileChoices).mock.calls[0]![2]
  vi.mocked(listNodeFileChoices).mockResolvedValueOnce(result('new.ts'))
  ui.input('@new')
  expect(oldSignal.aborted).toBe(true)
  await vi.advanceTimersByTimeAsync(80)
  finish(result('old.ts'))
  await nextTick(); await nextTick()
  expect(options()).toHaveLength(1)
  expect(walk(options()[0]!).some(node => node.text.includes('new.ts'))).toBe(true)
  expect(walk(popup).some(node => node.text.includes('old.ts'))).toBe(false)
})

test('polls a cold index and stops polling when ready; files remain usable after skill loading fails', async () => {
  vi.mocked(listNodeSkillChoices).mockRejectedValue(new Error('Skills unavailable'))
  vi.mocked(listNodeFileChoices).mockResolvedValueOnce({ ...emptyResult, indexing: true }).mockResolvedValueOnce(result('a.txt'))
  const ui = mount('@a')
  ui.input()
  await vi.advanceTimersByTimeAsync(80)
  expect(options()).toHaveLength(0)
  await vi.advanceTimersByTimeAsync(400)
  expect(options()).toHaveLength(1)
  expect(walk(popup).some(node => node.text === 'Skills unavailable')).toBe(true)
  await vi.advanceTimersByTimeAsync(1000)
  expect(listNodeFileChoices).toHaveBeenCalledTimes(2)
  options()[0]!.props.onClick()
  expect(ui.text.value).toContain('/work/src/a.txt')
})

test.each(['escape', 'disable', 'target'])('closes and cancels searches on %s', async action => {
  const ui = mount('@file')
  ui.input()
  if (action === 'escape') ui.key('Escape')
  if (action === 'disable') ui.disabled.value = true
  if (action === 'target') ui.currentTarget.value = { ...target, nodeId: 'other' }
  await nextTick()
  await vi.advanceTimersByTimeAsync(1000)
  expect(listNodeFileChoices).not.toHaveBeenCalled()
  expect(options()).toHaveLength(0)
})

test('arrow navigation selects files alongside skills and surfaces index errors and limits', async () => {
  vi.mocked(listNodeSkillChoices).mockResolvedValue([{ reference: 'one', name: 'one', description: '', source: 'user' }])
  vi.mocked(listNodeFileChoices).mockResolvedValue({ ...result('one.py'), truncated: true, error: 'Unreadable subdirectory' })
  const ui = mount('@one')
  ui.input()
  await vi.advanceTimersByTimeAsync(80)
  expect(options()).toHaveLength(2)
  expect(walk(popup).some(node => node.text === 'fileMention.truncated')).toBe(true)
  expect(walk(popup).some(node => node.text === 'Unreadable subdirectory')).toBe(true)
  ui.key('ArrowDown'); ui.key('Enter')
  expect(ui.text.value).toBe(fileMentionText('/work/src/one.py'))
  expect(ui.skills.value).toEqual([])
})

import { readFileSync } from 'node:fs'
import { compile } from '@vue/compiler-dom'
import { compileScript, parse } from '@vue/compiler-sfc'
import { transpileModule, ScriptTarget } from 'typescript'
import { describe, expect, it, vi } from 'vitest'
import * as Vue from 'vue'
import { createRenderer, h, nextTick, reactive } from 'vue'
import { setLocale } from '../src/i18n'
import type { MessageEnvelope } from '../src/apiTypes'
import { useMemoryTurnEntries, type FeedTurnEntry } from '../src/components/memoryFeedTools'
import { memoryTurnSegments } from '../src/components/memoryTurnSegments'

vi.mock('../src/components/MemoryMessageParts.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemoryMessageActions.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/MemoryMetadataMessage.vue', () => ({ default: { render: () => null } }))
import MemoryProgressGroup from '../src/components/MemoryProgressGroup.vue'

const { descriptor } = parse(readFileSync(new URL('../src/components/MemoryProgressGroup.vue', import.meta.url), 'utf8'))
const renderCode = compile(descriptor.template!.content, {
  mode: 'function', prefixIdentifiers: true,
  bindingMetadata: compileScript(descriptor, { id: 'progress-segments' }).bindings,
}).code
MemoryProgressGroup.render = new Function('Vue', transpileModule(renderCode, {
  compilerOptions: { target: ScriptTarget.ESNext },
}).outputText)(Vue)

type Host = { type: string; text: string; props: Record<string, any>; children: Host[]; parent?: Host }
const node = (type: string, text = ''): Host => ({ type, text, props: {}, children: [] })
const renderer = createRenderer<Host, Host>({
  createElement: type => node(type), createText: text => node('text', text), createComment: () => node('comment'),
  setText: (el, text) => { el.text = text }, setElementText: (el, text) => { el.text = text; el.children = [] },
  patchProp: (el, key, _prev, next) => { el.props[key] = next },
  insert(child, parent, anchor) {
    if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, child)
    child.parent = parent
  },
  remove(child) { child.parent?.children.splice(child.parent.children.indexOf(child), 1) },
  parentNode: el => el.parent || null,
  nextSibling: el => el.parent?.children[el.parent.children.indexOf(el) + 1] || null,
})
const nodes = (root: Host): Host[] => [root, ...root.children.flatMap(nodes)]
const buttons = (root: Host) => nodes(root).filter(n => n.props.class === 'progress-group-toggle')
const expandedCount = (root: Host) => nodes(root).filter(n => n.props.class === 'progress-group-list').length

function mount(lazyLoad = false) {
  const state = reactive({ sealed: false, lazyLoad })
  const request = vi.fn()
  const root = node('root')
  const app = renderer.createApp({ render: () => h('div', ['first', 'second'].map(key => h(MemoryProgressGroup, {
    key, entry: { type: 'progress_group', key, messages: [], startIndex: 1 },
    markdownPreview: false, sealed: state.sealed, lazyLoad: state.lazyLoad,
    summary: { item_count: 1, tool_count: 1 }, onRequestLoad: request,
  }))) })
  app.provide(Vue.ssrContextKey, {})
  app.mount(root)
  return { app, root, state, request }
}

describe('processing block disclosure lifecycle', () => {
  it('collapses the complete process on persistence and reopens all records in chronological order', async () => {
    const record = (id: string, role: string): MessageEnvelope => ({
      id, role, created_at: id, parts: [{ type: 'text', text: id }],
    })
    const messages = Vue.ref([record('user', 'user'), record('01-tool', 'tool'),
      record('02-announcement', 'assistant_progress'), record('03-tool', 'tool')])
    const entries = useMemoryTurnEntries(messages)
    const root = node('root')
    const request = vi.fn()
    const app = renderer.createApp({ render: () => h('div',
      memoryTurnSegments(entries.value[0] as FeedTurnEntry, undefined, true).map(block => block.type === 'message'
        ? h('p', { key: block.key }, String(block.message.id))
        : h(MemoryProgressGroup, { key: block.key, entry: block, completed: block.completed,
          sealed: block.sealed, markdownPreview: false, onRequestLoad: request })),
    ) })
    app.provide(Vue.ssrContextKey, {})
    app.mount(root)
    try {
      expect(nodes(root).some(n => n.type === 'p' && n.text === '02-announcement')).toBe(true)
      buttons(root)[0]!.props.onClick()
      await nextTick()
      expect(expandedCount(root)).toBe(1)

      messages.value.push(record('final', 'assistant'))
      await nextTick()
      expect(buttons(root)).toHaveLength(1)
      expect(expandedCount(root)).toBe(0)
      expect(nodes(root).filter(n => n.type === 'p').map(n => n.text)).toEqual(['final'])
      buttons(root)[0]!.props.onClick()
      await nextTick()
      const timestamps = nodes(root).filter(n => n.props.class === 'progress-message-head')
        .map(n => n.children[1]?.text)
      expect(timestamps).toEqual(['01-tool', '02-announcement', '03-tool'])
      expect(request).not.toHaveBeenCalled()
    } finally {
      app.unmount()
    }
  })

  it('updates the mounted progress label and counts when the locale changes', async () => {
    setLocale('en-US')
    const view = mount(true)
    const text = (className: string) => nodes(view.root).find(n => n.props.class === className)?.text
    try {
      expect(text('progress-group-role')).toBe('Progress')
      expect(text('progress-group-count')).toBe('1 item · 1 tool')
      setLocale('zh-CN')
      await nextTick()
      expect(text('progress-group-role')).toBe('处理过程')
      expect(text('progress-group-count')).toBe('1 条记录 · 1 次工具调用')
      expect(view.request).not.toHaveBeenCalled()
    } finally {
      view.app.unmount()
      setLocale('en-US')
    }
  })

  it('collapses on assistant commit and allows reopening just that sealed block', async () => {
    const view = mount()
    buttons(view.root)[0]!.props.onClick()
    await nextTick()
    expect(expandedCount(view.root)).toBe(1)
    view.state.sealed = true
    await nextTick()
    expect(expandedCount(view.root)).toBe(0)
    buttons(view.root)[0]!.props.onClick()
    await nextTick()
    expect(expandedCount(view.root)).toBe(1)
    view.app.unmount()
  })

  it('opens only the requested block after shared turn details arrive', async () => {
    const view = mount(true)
    view.state.sealed = true
    await nextTick()
    buttons(view.root)[0]!.props.onClick()
    expect(view.request).toHaveBeenCalledTimes(1)
    expect(expandedCount(view.root)).toBe(0)
    view.state.lazyLoad = false
    await nextTick()
    expect(expandedCount(view.root)).toBe(1)
    view.app.unmount()
  })

  it('does not reopen a sealed block when its pending detail request completes', async () => {
    const view = mount(true)
    buttons(view.root)[0]!.props.onClick()
    view.state.sealed = true
    await nextTick()
    view.state.lazyLoad = false
    await nextTick()
    expect(expandedCount(view.root)).toBe(0)
    view.app.unmount()
  })
})

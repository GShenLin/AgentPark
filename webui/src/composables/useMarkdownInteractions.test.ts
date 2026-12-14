import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { effectScope, inject, ref, type EffectScope } from 'vue'
import type { MessageEnvelope } from '../api'
import type { ParsedFilePatch } from '../utils/responseMetadataDiff'
import { collectMessageFilePatches } from '../components/memoryFileLinks'
import { renderMarkdownText } from '../components/memoryMarkdown'
import { useMarkdownInteractions } from './useMarkdownInteractions'

vi.mock('vue', async original => ({ ...await original<typeof import('vue')>(), inject: vi.fn() }))
vi.mock('../components/memoryFileLinks', async original => ({
  ...await original<typeof import('../components/memoryFileLinks')>(), collectMessageFilePatches: vi.fn(),
}))
const scopes: EffectScope[] = []
const open = vi.fn(), alert = vi.fn()
const message: MessageEnvelope = { id: 'm', role: 'assistant', created_at: '', parts: [] }
const patch: ParsedFilePatch = { path: 'src/demo.ts', operation: 'update_file', hunks: [], rawPatch: 'diff' }

beforeEach(() => {
  vi.mocked(inject).mockReturnValue(open)
  vi.mocked(collectMessageFilePatches).mockReturnValue([])
  vi.stubGlobal('window', { location: { origin: 'http://127.0.0.1:8788' }, alert })
})
afterEach(() => { scopes.splice(0).forEach(scope => scope.stop()); vi.clearAllMocks(); vi.unstubAllGlobals() })

function interaction(options: Parameters<typeof useMarkdownInteractions>[0] = {}) {
  const scope = effectScope(); scopes.push(scope)
  return scope.run(() => useMarkdownInteractions(options))!
}
function link(href: string) {
  const anchor = { getAttribute: () => href, closest: (selector: string) => selector === 'a' ? anchor : null }
  return { target: anchor, defaultPrevented: false, preventDefault(this: { defaultPrevented: boolean }) { this.defaultPrevented = true } } as unknown as MouseEvent
}

it('cancels navigation synchronously in all hosts and opens the node preview', async () => {
  const event = link('Docs/%E8%AF%B4%E6%98%8E.md')
  const pending = interaction().handleClick(event)
  expect(event.defaultPrevented).toBe(true)
  await pending
  expect(open).toHaveBeenCalledExactlyOnceWith('Docs/说明.md', undefined, undefined)
})
it('leaves external websites and section anchors to the browser', async () => {
  const controller = interaction()
  for (const href of ['https://example.com/doc.md', '#section']) {
    const event = link(href); await controller.handleClick(event)
    expect(event.defaultPrevented).toBe(false)
  }
  expect(open).not.toHaveBeenCalled()
})
it('opens matching changes in the shared diff dialog', async () => {
  vi.mocked(collectMessageFilePatches).mockReturnValue([patch])
  const controller = interaction({ message: () => message })
  await controller.handleClick(link('src/demo.ts'))
  expect(controller.diffPatches.value).toEqual([patch])
  expect(open).not.toHaveBeenCalled()
  controller.closeDiff(); expect(controller.diffPatches.value).toEqual([])
})
it('opens an explicit source location instead of a diff, using the sender context', async () => {
  vi.mocked(collectMessageFilePatches).mockReturnValue([patch])
  const sender = { graphId: 'group', nodeId: 'sender' }
  const load = vi.fn()
  const controller = interaction({ message: () => message, context: () => sender, metadata: () => ({ deferred: true, load }) })
  await controller.handleClick(link('src/demo.ts#L18-L20'))
  expect(open).toHaveBeenCalledExactlyOnceWith('src/demo.ts', sender, { line: 18, endLine: 20 })
  expect(load).not.toHaveBeenCalled()
  expect(controller.diffPatches.value).toEqual([])
})
it('keeps a rendered Windows absolute source citation in preview even after matching changes load', async () => {
  const current = ref(message)
  const controller = interaction({ message: () => current.value })
  const path = 'E:/Project/AgentPark/webui/src/components/MemoryFilePreview.vue'
  const html = renderMarkdownText(`[文件预览的滚动定位逻辑，第 26–32 行](/${path}#L26-L32)。`)
  const href = html.match(/<a href="([^"]+)"/)?.[1]
  expect(href).toBe(`/${path}#L26-L32`)
  await controller.handleClick(link(href!))

  vi.mocked(collectMessageFilePatches).mockReturnValue([{ ...patch, path: 'webui/src/components/MemoryFilePreview.vue' }])
  current.value = { ...message }
  await controller.handleClick(link(href!))
  expect(open.mock.calls).toEqual(Array(2).fill([path, undefined, { line: 26, endLine: 32 }]))
  expect(controller.diffPatches.value).toEqual([])
})
it('loads deferred metadata before choosing diff or content', async () => {
  const current = ref(message)
  const metadata = { deferred: true, load: vi.fn(async () => {
    metadata.deferred = false
    vi.mocked(collectMessageFilePatches).mockReturnValue([patch])
    current.value = { ...message }
  }) }
  const controller = interaction({ message: () => current.value, metadata: () => metadata })
  await controller.handleClick(link('src/demo.ts'))
  expect(metadata.load).toHaveBeenCalledOnce()
  expect(controller.diffPatches.value).toEqual([patch])
  expect(open).not.toHaveBeenCalled()
})
it('reports metadata failure through the same error path without silently opening another file', async () => {
  const controller = interaction({ message: () => message, metadata: () => ({ deferred: true, load: async () => { throw new Error('metadata unavailable') } }) })
  await controller.handleClick(link('src/demo.ts'))
  expect(alert).toHaveBeenCalledExactlyOnceWith('metadata unavailable')
  expect(open).not.toHaveBeenCalled()
})
it('uses the document navigation callback for links inside a preview', async () => {
  const navigate = vi.fn()
  await interaction({ openFile: navigate, documentPath: () => 'D:/Docs/a.md' }).handleClick(link('../other.md:8'))
  expect(navigate).toHaveBeenCalledExactlyOnceWith('D:/Docs/../other.md', { line: 8 })
  expect(open).not.toHaveBeenCalled()
})
it('uses one image enlargement policy and cancels linked image navigation', async () => {
  const image = { src: 'image.png', currentSrc: 'resolved.png', alt: 'reference' }
  const event = { target: { closest: (selector: string) => selector === 'img' ? image : null }, defaultPrevented: false, preventDefault(this: { defaultPrevented: boolean }) { this.defaultPrevented = true } } as unknown as MouseEvent
  const controller = interaction(); await controller.handleClick(event)
  expect(controller.previewImage.value).toEqual({ src: 'resolved.png', alt: 'reference' })
  expect(event.defaultPrevented).toBe(true)
  expect(open).not.toHaveBeenCalled()
})
it('reports a missing preview owner consistently', async () => {
  vi.mocked(inject).mockReturnValue(null)
  await interaction().handleClick(link('Docs/说明.md'))
  expect(alert).toHaveBeenCalledExactlyOnceWith('无法预览文件：当前会话未提供文件预览上下文。')
})

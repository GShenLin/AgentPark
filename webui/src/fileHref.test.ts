import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { setActiveApiBase } from './api'
import { fileHref } from './fileHref'
import { localFileLinkFromAnchor } from './components/memoryFileLinks'

const context = { nodeId: 'Hermes Agent1', graphId: 'DemoGame' }
beforeEach(() => {
  const state = new Map<string, string>()
  vi.stubGlobal('window', { location: { origin: 'http://127.0.0.1:8788' }, localStorage: { getItem: (key: string) => state.get(key), setItem: (key: string, value: string) => state.set(key, value) } })
})
afterEach(() => vi.unstubAllGlobals())

it.each(['Docs/配置说明.md', 'D:/文件/#问题?100%25.md', '\\\\server\\share\\中文.md', '/memories/DemoGame/Agent/image.png'])(
  'keeps exact filesystem characters and workspace context: %s', path => {
    const url = new URL(fileHref(path, context), window.location.origin)
    expect(url.searchParams.get('path')).toBe(path)
    expect(url.searchParams.get('node_id')).toBe(context.nodeId)
    expect(url.searchParams.get('graph_id')).toBe(context.graphId)
  },
)
it('uses the selected server for media as well as JSON requests', () => {
  setActiveApiBase('http://192.0.2.10:8788')
  const href = fileHref('Docs/说明.md', context)
  expect(href).toMatch(/^http:\/\/192\.0\.2\.10:8788\/api\/files\/raw/)
  expect(localFileLinkFromAnchor({ getAttribute: () => href } as unknown as HTMLAnchorElement)?.path).toBe('Docs/说明.md')
})
it('leaves external URLs alone and keeps explicit downloads out of preview interception', () => {
  expect(fileHref('https://example.com/photo.png', context)).toBe('https://example.com/photo.png')
  const href = fileHref('Docs/说明.md', context, true)
  expect(new URL(href, window.location.origin).searchParams.get('download')).toBe('true')
  expect(localFileLinkFromAnchor({ getAttribute: () => href } as unknown as HTMLAnchorElement)).toBeNull()
})

it('keeps source anchors from file URIs separate from the raw file path', () => {
  const href = fileHref('file:///D:/project/test.cpp#L12-L14', context)
  const url = new URL(href, window.location.origin)
  expect(url.searchParams.get('path')).toBe('D:/project/test.cpp')
  expect(url.hash).toBe('#L12-L14')
  expect(localFileLinkFromAnchor({ getAttribute: () => href } as unknown as HTMLAnchorElement)?.location).toEqual({ line: 12, endLine: 14 })
})

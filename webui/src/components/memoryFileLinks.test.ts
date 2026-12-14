import { describe, expect, it, vi } from 'vitest'
import { localFileLinkFromAnchor } from './memoryFileLinks'

const origin = 'http://127.0.0.1:8788'
vi.stubGlobal('window', { location: { origin } })
const file = 'Docs/Configuration_配置说明/峭壁Spline移动触发器配置说明.md'
function link(href: string) {
  return localFileLinkFromAnchor({ getAttribute: () => href } as unknown as HTMLAnchorElement)
}

describe('conversation file links', () => {
  it('decodes the reported relative and browser-expanded links', () => {
    expect(link(encodeURI(file))?.path).toBe(file)
    expect(link(`${origin}/${encodeURI(file)}`)?.path).toBe(file)
  })
  it.each([
    ['D:/project with spaces/test.cpp:12:3', 'D:/project with spaces/test.cpp', { line: 12 }],
    ['/D:/project/test.cpp:12', 'D:/project/test.cpp', { line: 12 }],
    ['file:///D:/project%20with%20spaces/test.cpp#L12C3', 'D:/project with spaces/test.cpp', { line: 12 }],
    ['test.cpp:12', 'test.cpp', { line: 12 }],
    ['Source/test.cpp#L12-L16', 'Source/test.cpp', { line: 12, endLine: 16 }],
    [`${origin}/Source/test.cpp#L12-L16`, 'Source/test.cpp', { line: 12, endLine: 16 }],
    [`${origin}/memories/Graph/test.cpp#L12`, '/memories/Graph/test.cpp', { line: 12 }],
  ])('keeps the source location as well as the path: %s', (href, path, location) => {
    expect(link(href)).toMatchObject({ path, location })
  })
  it('does not mistake encoded filename characters or invalid ranges for locations', () => {
    expect(link('Source/test%23L12')?.path).toBe('Source/test#L12')
    expect(link('Source/test.cpp#L0')?.location).toBeUndefined()
    expect(link('Source/test.cpp#L12-L2')?.location).toBeUndefined()
  })
  it('extracts explicit raw file links', () => {
    for (const prefix of ['', origin]) {
      expect(link(`${prefix}/api/files/raw?path=${encodeURIComponent('D:/中文/说明.md')}#L4`)).toMatchObject({ path: 'D:/中文/说明.md', location: { line: 4 } })
    }
  })
  it('leaves external URLs, API routes and navigation links alone', () => {
    for (const href of ['https://example.com/guide.md', `${origin}/api/status.json`, `${origin}/mobile`, '#part', 'mailto:a@example.com']) {
      expect(link(href)).toBeNull()
    }
  })
})

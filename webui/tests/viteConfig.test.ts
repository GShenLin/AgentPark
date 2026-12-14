import fs from 'node:fs'
import { afterEach, describe, expect, it, vi } from 'vitest'
import viteConfig from '../vite.config'

afterEach(() => vi.restoreAllMocks())

describe('workspace configuration for Vite', () => {
  it('does not read local settings when building static assets', () => {
    const read = vi.spyOn(fs, 'readFileSync')
    const config = viteConfig({ command: 'build', mode: 'production' })

    expect(read).not.toHaveBeenCalled()
    expect(config).not.toHaveProperty('server')
  })

  it('proxies to the default loopback endpoint when local settings are absent', () => {
    vi.spyOn(fs, 'readFileSync').mockImplementation(() => {
      throw Object.assign(new Error('Missing config'), { code: 'ENOENT' })
    })

    const config = viteConfig({ command: 'serve', mode: 'development' })
    expect(config).toMatchObject({ server: { proxy: { '/api': { target: 'http://127.0.0.1:8766' } } } })
  })

  it('uses the configured backend for the existing proxy routes', () => {
    vi.spyOn(fs, 'readFileSync').mockReturnValue('{"server":{"host":"0.0.0.0","port":9101}}')

    const { server } = viteConfig({ command: 'serve', mode: 'development' })
    expect(server?.proxy).toEqual({
      '^/api/(?:files/(?:preview|open-containing-folder)|graphs/[^/]+/open-folder)(\\?|$)': {
        target: 'http://127.0.0.1:9101',
      },
      '/api': { target: 'http://127.0.0.1:9101', changeOrigin: true },
      '/memories': { target: 'http://127.0.0.1:9101', changeOrigin: true },
    })
  })

  it.each([
    ['{', SyntaxError],
    ['{"server":{"port":"8766bad"}}', /server\.port/],
  ] as const)('reports malformed serving config (%s)', (settings, error) => {
    vi.spyOn(fs, 'readFileSync').mockReturnValue(settings)

    expect(() => viteConfig({ command: 'serve', mode: 'development' })).toThrow(error)
  })

  it('does not treat access errors as a missing file', () => {
    vi.spyOn(fs, 'readFileSync').mockImplementation(() => {
      throw Object.assign(new Error('Access denied'), { code: 'EACCES' })
    })

    expect(() => viteConfig({ command: 'serve', mode: 'development' })).toThrow('Access denied')
  })
})

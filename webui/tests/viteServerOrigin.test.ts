import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterAll, afterEach, expect, it } from 'vitest'
import { loadServerOrigin } from '../vite.config'

const dir = mkdtempSync(join(tmpdir(), 'agentpark-vite-'))
const config = join(dir, 'config.json')
afterAll(() => rmSync(dir, { recursive: true }))
afterEach(() => rmSync(config, { force: true }))

it('uses the backend default for a missing file or omitted server settings', () => {
  expect(loadServerOrigin(config)).toBe('http://127.0.0.1:8766')
  writeFileSync(config, '{}')
  expect(loadServerOrigin(config)).toBe('http://127.0.0.1:8766')
})

it('respects the configured proxy target', () => {
  writeFileSync(config, '{"server":{"host":"localhost","port":9000}}')
  expect(loadServerOrigin(config)).toBe('http://localhost:9000')
})

it('reports broken JSON and invalid ports', () => {
  writeFileSync(config, '{')
  expect(() => loadServerOrigin(config)).toThrow(SyntaxError)
  writeFileSync(config, '{"server":{"port":"9000oops"}}')
  expect(() => loadServerOrigin(config)).toThrow('server.port')
})

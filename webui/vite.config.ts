import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { viteStaticCopy } from 'vite-plugin-static-copy'

const workspaceDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const workspaceConfigPath = path.join(workspaceDir, 'config', 'config.json')

// Match read_server_settings in src/workspace_settings.py for unconfigured workspaces.
export function loadServerOrigin(configPath = workspaceConfigPath): string {
  let payload: unknown
  try {
    payload = JSON.parse(fs.readFileSync(configPath, 'utf-8'))
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error
    payload = {}
  }
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
    throw new Error('config/config.json must contain a top-level object.')
  }
  const server = 'server' in payload ? payload.server ?? {} : {}
  if (!server || typeof server !== 'object' || Array.isArray(server)) {
    throw new Error("config/config.json field 'server' must be an object.")
  }
  const host = String(('host' in server && server.host) || '').trim() || '127.0.0.1'
  const value = 'port' in server ? server.port : 8766
  const port = typeof value === 'string' && /^\+?\d+$/.test(value.trim()) ? Number(value) : value
  if (typeof port !== 'number' || !Number.isInteger(port) || port <= 0 || port > 65535) {
    throw new Error("config/config.json field 'server.port' must be between 1 and 65535.")
  }
  const proxyHost = host === '0.0.0.0' || host === '::' ? '127.0.0.1' : host
  return `http://${proxyHost}:${port}`
}

export const sharedConfig = defineConfig({
  plugins: [vue(), viteStaticCopy({ targets: [{
    // The TFLite loader resolves sibling files by name; keep those names intact.
    src: ['tflite_web_api_cc*.{js,wasm}', 'dtln_aec_128_{1,2}.tflite']
      .map(pattern => `node_modules/@sapphi-red/dtln-web/dist/${pattern}`),
    dest: 'assets/dtln-aec-0.1.4',
    rename: { stripBase: true },
  }] })],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id === '\0commonjsHelpers.js') return 'vendor-commonjs'
          if (!id.includes('node_modules')) return undefined
          // The echo loader resolves its scripts relative to the page on import.
          // Keep it out of Board startup until the user opens desktop audio.
          if (id.includes('@sapphi-red/dtln-web')) return 'vendor-echo'
          if (id.includes('@volcengine/rtc')) return 'vendor-rtc'
          if (id.includes('marked') || id.includes('katex')) return 'vendor-markdown'
          if (id.includes('@tanstack/vue-virtual') || id.includes('@noble/curves') || id.includes('jsqr') || id.includes('qrcode')) {
            return 'vendor-utils'
          }
          if (id.includes('/vue/') || id.includes('\\vue\\') || id.includes('@vue/')) return 'vendor-vue'
          return undefined
        },
      },
    },
  },
})

export default defineConfig(({ command }) => {
  if (command === 'build') return sharedConfig
  const serverOrigin = loadServerOrigin()
  return {
    ...sharedConfig,
    server: {
      proxy: {
        // Preserve the browser-facing host for the native folder action's origin check.
        '^/api/(?:files/(?:preview|open-containing-folder)|graphs/[^/]+/open-folder)(\\?|$)': {
          target: serverOrigin,
        },
        '/api': {
          target: serverOrigin,
          changeOrigin: true,
        },
        '/memories': {
          target: serverOrigin,
          changeOrigin: true,
        },
      },
    },
  }
})

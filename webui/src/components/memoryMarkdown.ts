import katex from 'katex'
import { Marked, Renderer, marked, type MarkedExtension, type Tokens } from 'marked'
import markedKatex from 'marked-katex-extension'
import type { FileReadContext } from '../api'
import { fileHref } from '../fileHref'
import { documentFilePath, localFileLinkFromHref } from './memoryFileLinks'

export type MarkdownFileContext = { context?: FileReadContext | null; documentPath?: string }

const displayLatexRule = /^\\\[\s*([\s\S]*?)\s*\\\](?:\n|$)/
const inlineLatexRule = /^\\\((.+?)\\\)/

const standardLatexDelimiters: MarkedExtension = {
  extensions: [
    {
      name: 'displayLatex',
      level: 'block',
      start(src) {
        const index = src.indexOf('\\[')
        return index >= 0 ? index : undefined
      },
      tokenizer(src) {
        const match = src.match(displayLatexRule)
        if (!match) return undefined
        return {
          type: 'displayLatex',
          raw: match[0],
          text: String(match[1] || '').trim(),
          displayMode: true,
        }
      },
      renderer(token) {
        return `${katex.renderToString(String(token.text || ''), {
          displayMode: true,
          throwOnError: false,
        })}\n`
      },
    },
    {
      name: 'inlineLatex',
      level: 'inline',
      start(src) {
        const index = src.indexOf('\\(')
        return index >= 0 ? index : undefined
      },
      tokenizer(src) {
        const match = src.match(inlineLatexRule)
        if (!match) return undefined
        return {
          type: 'inlineLatex',
          raw: match[0],
          text: String(match[1] || '').trim(),
          displayMode: false,
        }
      },
      renderer(token) {
        return katex.renderToString(String(token.text || ''), {
          displayMode: false,
          throwOnError: false,
        })
      },
    },
  ],
}

marked.use(markedKatex({ throwOnError: false }))
marked.use(standardLatexDelimiters)
const liveMarked = new Marked()

function escapeHtml(value: string) {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

function languageClass(lang: string | undefined) {
  const value = String(lang || '').trim().split(/\s+/)[0]
  if (!value) return ''
  return ` class="language-${escapeHtml(value)}"`
}

function renderCodeBlock({ text, lang, escaped }: Pick<Tokens.Code, 'text' | 'lang' | 'escaped'>) {
  const code = escaped ? text : escapeHtml(text)
  const className = languageClass(lang)
  return `<div class="markdown-code-block"><pre><code${className}>${code}</code></pre><button type="button" class="markdown-code-copy" aria-label="Copy code" title="Copy code">Copy</button></div>`
}

export function resolveMarkdownImageHref(value: string, options: MarkdownFileContext = {}) {
  const href = String(value || '').trim()
  const file = localFileLinkFromHref(href)
  if (!file) return href
  return fileHref(options.documentPath ? documentFilePath(file.path, options.documentPath) : file.path, options.context)
}

function rewriteSrcsetValue(srcset: string, options: MarkdownFileContext): string {
  return srcset
    .split(',')
    .map(entry => {
      const trimmed = entry.trim()
      if (!trimmed) return trimmed
      const splitIndex = trimmed.search(/\s/)
      if (splitIndex < 0) return resolveMarkdownImageHref(trimmed, options)
      const url = trimmed.slice(0, splitIndex)
      const descriptor = trimmed.slice(splitIndex)
      return `${resolveMarkdownImageHref(url, options)}${descriptor}`
    })
    .join(', ')
}

export function rewriteHtmlMediaUrls(html: string, options: MarkdownFileContext = {}): string {
  if (!html || !/<(?:img|source)\b/i.test(html)) return html
  return html.replace(/<(img|source)\b([^>]*)>/gi, (_fullTag, tagName: string, attrs: string) => {
    const rewrittenAttrs = attrs
      .replace(/(\bsrc\s*=\s*)(["'])([^"']+)\2/gi, (_, prefix: string, quote: string, url: string) => {
        const resolved = resolveMarkdownImageHref(url, options)
        return `${prefix}${quote}${escapeHtml(resolved)}${quote}`
      })
      .replace(/(\bsrcset\s*=\s*)(["'])([^"']+)\2/gi, (_, prefix: string, quote: string, srcset: string) => {
        const resolved = rewriteSrcsetValue(srcset, options)
        return `${prefix}${quote}${escapeHtml(resolved)}${quote}`
      })
    return `<${tagName}${rewrittenAttrs}>`
  })
}

function renderImage({ href, title, text }: Tokens.Image, options: MarkdownFileContext) {
  const resolvedHref = resolveMarkdownImageHref(href, options)
  const titleAttribute = title ? ` title="${escapeHtml(title)}"` : ''
  return `<img src="${escapeHtml(resolvedHref)}" alt="${escapeHtml(text)}"${titleAttribute}>`
}

function createMarkdownRenderer(options: MarkdownFileContext = {}) {
  const renderer = new Renderer()
  renderer.code = renderCodeBlock
  renderer.image = image => renderImage(image, options)
  renderer.html = token => rewriteHtmlMediaUrls(typeof token === 'string' ? token : token.text, options)
  return renderer
}

marked.use({ renderer: createMarkdownRenderer() })
liveMarked.use({ renderer: createMarkdownRenderer() })

function normalizeMemoryRole(role: string) {
  const value = String(role || '').trim().toLowerCase()
  if (!value) return 'other'
  if (value.includes('user') || value.includes('human')) return 'user'
  if (value.includes('assistant') || value.includes('agent')) return 'assistant'
  if (value.includes('system')) return 'system'
  if (value.includes('commentary') || value.includes('reasoning')) return 'commentary'
  if (value.includes('tool')) return 'tool'
  const safe = value.replace(/[^a-z0-9_-]/g, '')
  return safe || 'other'
}

function memoryRoleLabel(roleKey: string, rawRole: string) {
  if (roleKey === 'user') return 'User'
  if (roleKey === 'assistant') return 'Assistant'
  if (roleKey === 'system') return 'System'
  if (roleKey === 'commentary') return 'Commentary'
  if (roleKey === 'tool') return 'Tool'
  const text = String(rawRole || '').trim()
  return text || 'Other'
}

const MD_CACHE_LIMIT = 512
const mdCache = new Map<string, string>()
const liveBlockCache = new Map<string, string>()

function contextCacheKey(options: MarkdownFileContext): string {
  const doc = options.documentPath || ''
  const ctx = options.context
  if (!ctx) return `${doc}|`
  return `${doc}|${ctx.graphId || ''}:${ctx.nodeId || ''}`
}

function lruGet(cache: Map<string, string>, key: string): string | undefined {
  const hit = cache.get(key)
  if (hit === undefined) return undefined
  cache.delete(key)
  cache.set(key, hit)
  return hit
}

function lruSet(cache: Map<string, string>, key: string, value: string): void {
  if (cache.has(key)) cache.delete(key)
  else if (cache.size >= MD_CACHE_LIMIT) {
    const oldest = cache.keys().next().value
    if (oldest !== undefined) cache.delete(oldest)
  }
  cache.set(key, value)
}

function splitTopLevelBlocks(text: string): string[] | null {
  if (/^[ ]{0,3}\[[^\]]+\]:/m.test(text)) return null
  const lines = text.split('\n')
  const blocks: string[] = []
  let current: string[] = []
  let fenceChar = ''
  let fenceLen = 0
  let inListOrQuote = false

  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i]!
    const trimmed = line.trimStart()
    if (fenceChar) {
      current.push(line)
      const closeMatch = trimmed.match(new RegExp(`^(${fenceChar}{${fenceLen},})\\s*$`))
      if (closeMatch) {
        fenceChar = ''
        fenceLen = 0
      }
      continue
    }
    const openMatch = trimmed.match(/^(`{3,}|~{3,})(.*)$/)
    if (openMatch && !(openMatch[1]!.startsWith('`') && openMatch[2]!.includes('`'))) {
      fenceChar = openMatch[1]![0]!
      fenceLen = openMatch[1]!.length
      current.push(line)
      continue
    }
    if (line.trim() === '') {
      const next = lines[i + 1] ?? ''
      // Keep multi-paragraph lists/blockquotes together when the next line continues them.
      if (inListOrQuote && (/^(?:>|\s*(?:[-+*]|\d+[.)])\s| {2,}|\t)/.test(next))) {
        current.push(line)
        continue
      }
      if (current.length) {
        blocks.push(current.join('\n') + '\n')
        current = []
        inListOrQuote = false
      }
      continue
    }
    if (!current.length) {
      inListOrQuote = /^(?:>|\s*(?:[-+*]|\d+[.)])\s)/.test(line)
    }
    current.push(line)
  }
  if (current.length) blocks.push(current.join('\n'))
  return blocks.length ? blocks : null
}

function parseLiveSingle(text: string, options: MarkdownFileContext, keyPrefix: string): string {
  const key = `${keyPrefix}|${text}`
  const cached = lruGet(liveBlockCache, key)
  if (cached !== undefined) return cached
  const rendered = liveMarked.parse(text, { async: false, renderer: createMarkdownRenderer(options) })
  const html = typeof rendered === 'string' ? rendered : text
  lruSet(liveBlockCache, key, html)
  return html
}

export function renderMarkdownText(text: string, options: MarkdownFileContext = {}): string {
  if (!text) return ''
  const key = `k|${contextCacheKey(options)}|${text}`
  const cached = lruGet(mdCache, key)
  if (cached !== undefined) return cached
  const rendered = marked.parse(text, { async: false, renderer: createMarkdownRenderer(options) })
  const html = typeof rendered === 'string' ? rendered : text
  lruSet(mdCache, key, html)
  return html
}

/** A complete JSON reply is a single code block. Its string values are data,
 * even when they contain links, Markdown delimiters or several pages of logs. */
export function renderConversationMarkdown(text: string, options: MarkdownFileContext = {}): string {
  const cacheKey = `conv|${contextCacheKey(options)}|${text}`
  const cached = lruGet(mdCache, cacheKey)
  if (cached !== undefined) return cached
  const source = text.trim()
  let html: string | null = null
  if ((source.startsWith('{') && source.endsWith('}')) || (source.startsWith('[') && source.endsWith(']'))) {
    let isJson = true
    try {
      JSON.parse(source)
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error
      isJson = false
    }
    if (isJson) html = renderCodeBlock({ text, lang: 'json' })
  }
  if (html === null) html = renderMarkdownText(text, options)
  lruSet(mdCache, cacheKey, html)
  return html
}

export function createIncrementalMarkdownRenderer() {
  let prevCtxKey = ''
  let prevBlocks: string[] = []
  let prevHtmls: string[] = []

  return function renderIncremental(text: string, options: MarkdownFileContext = {}): string {
    if (!text) return ''
    const ctxKey = contextCacheKey(options)
    if (ctxKey !== prevCtxKey) {
      prevCtxKey = ctxKey
      prevBlocks = []
      prevHtmls = []
    }
    const blocks = splitTopLevelBlocks(text)
    if (!blocks) {
      const rendered = liveMarked.parse(text, { async: false, renderer: createMarkdownRenderer(options) })
      return typeof rendered === 'string' ? rendered : text
    }
    const lastIdx = blocks.length - 1
    let sameUntil = 0
    while (sameUntil < lastIdx && sameUntil < prevBlocks.length && blocks[sameUntil] === prevBlocks[sameUntil]) {
      sameUntil += 1
    }
    const htmls: string[] = prevHtmls.slice(0, sameUntil)
    for (let i = sameUntil; i < blocks.length; i += 1) {
      const block = blocks[i]!
      if (i < lastIdx) {
        htmls.push(parseLiveSingle(block, options, ctxKey))
      } else {
        const rendered = liveMarked.parse(block, { async: false, renderer: createMarkdownRenderer(options) })
        htmls.push(typeof rendered === 'string' ? rendered : block)
      }
    }
    prevBlocks = blocks
    prevHtmls = htmls
    return htmls.join('')
  }
}

export function renderMarkdownTextWithoutKatex(text: string, options: MarkdownFileContext = {}): string {
  if (!text) return ''
  const blocks = splitTopLevelBlocks(text)
  if (!blocks || blocks.length <= 1) {
    const rendered = liveMarked.parse(text, { async: false, renderer: createMarkdownRenderer(options) })
    return typeof rendered === 'string' ? rendered : text
  }
  const ctxKey = contextCacheKey(options)
  let out = ''
  const lastIdx = blocks.length - 1
  for (let i = 0; i < lastIdx; i += 1) {
    out += parseLiveSingle(blocks[i]!, options, ctxKey)
  }
  const tail = blocks[lastIdx]!
  const tailHtml = liveMarked.parse(tail, { async: false, renderer: createMarkdownRenderer(options) })
  out += typeof tailHtml === 'string' ? tailHtml : tail
  return out
}

function renderMemoryLogMarkdown(text: string, options: MarkdownFileContext) {
  const headerRe = /^\*\*\[([^\]]+)\]\s+(.+?)\*\*:\s?(.*)$/
  const rawLines = String(text || '').split(/\r?\n/)
  const blocks: Array<{ time: string; role: string; bodyLines: string[] }> = []
  let current: { time: string; role: string; bodyLines: string[] } | null = null

  const flush = () => {
    if (!current) return
    const hasContent = current.bodyLines.some((line) => String(line).trim().length > 0)
    if (hasContent) blocks.push(current)
    current = null
  }

  for (const line of rawLines) {
    const match = line.match(headerRe)
    if (match) {
      flush()
      current = { time: match[1] || '', role: match[2] || '', bodyLines: [] }
      if (match[3] != null && String(match[3]).length > 0) {
        current.bodyLines.push(String(match[3]))
      }
      continue
    }
    if (current) current.bodyLines.push(line)
  }
  flush()

  if (!blocks.length) return null

  const items = blocks
    .map((block) => {
      const roleKey = normalizeMemoryRole(block.role)
      const roleLabel = memoryRoleLabel(roleKey, block.role)
      const bodyMarkdown = block.bodyLines.join('\n').trim()
      const bodyHtml = bodyMarkdown ? renderMarkdownText(bodyMarkdown, options) : ''
      return `<div class="mem-msg mem-msg-${escapeHtml(roleKey)}"><div class="mem-msg-head"><span class="mem-role mem-role-${escapeHtml(roleKey)}">${escapeHtml(roleLabel)}</span><span class="mem-time">${escapeHtml(block.time)}</span></div><div class="mem-msg-body">${bodyHtml}</div></div>`
    })
    .join('')

  return `<div class="mem-log">${items}</div>`
}

export function renderMemoryMarkdown(text: string, options: MarkdownFileContext = {}) {
  if (!text) return ''
  try {
    const memoryHtml = renderMemoryLogMarkdown(text, options)
    return memoryHtml ?? renderMarkdownText(text, options)
  } catch {
    return String(text)
  }
}

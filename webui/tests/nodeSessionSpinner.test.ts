import { createSSRApp, h } from 'vue'
import { readFileSync } from 'node:fs'
import { renderToString } from 'vue/server-renderer'
import { compileStyle, parse } from '@vue/compiler-sfc'
import postcss from 'postcss'
import { describe, expect, it } from 'vitest'
import NodeSessionListItem from '../src/components/NodeSessionListItem.vue'
import source from '../src/components/ProcessingSpinner.vue?raw'
import type { NodeSession } from '../src/nodeSessionsApi'

const workspace = readFileSync(new URL('../src/styles/workspaceDefault.css', import.meta.url), 'utf8')

const session: NodeSession = {
  id: 'session', title: '测试会话', created_at: '', archived: false,
  title_source: 'manual', processing: false, unread_completion_id: null, read_completion_cursor: null,
}

describe('session processing indicator', () => {
  it.each([
    [true, null, 'session-spinner', '正在处理中'],
    [true, 'completion', 'session-spinner', '正在处理中'],
    [false, 'completion', 'session-unread-dot', '已落盘未阅读'],
    [false, null, null, ''],
  ] as const)('renders processing=%s unread=%s', async (processing, unread, indicator, status) => {
    const html = await renderToString(createSSRApp({
      render: () => h(NodeSessionListItem, {
        session: { ...session, processing, unread_completion_id: unread }, selected: true,
      }),
    }))
    for (const name of ['session-spinner', 'session-unread-dot']) {
      expect(html.includes(`class="${name}"`)).toBe(name === indicator)
    }
    expect(html).toContain(`aria-label="测试会话${status ? ` · ${status}` : ''}"`)
  })

  it('keeps the scoped rotation continuous, including reduced motion', () => {
    const style = parse(source).descriptor.styles[0]!
    const compiled = compileStyle({ source: style.content, filename: 'ProcessingSpinner.vue',
      id: 'data-v-session-test', scoped: true })
    expect(compiled.errors).toEqual([])
    const root = postcss.parse(compiled.code)
    const animations: string[] = []
    root.walkDecls('animation', declaration => { animations.push(declaration.value) })
    expect(animations).toEqual(['session-spin-session-test 0.85s linear infinite'])
    const keyframes: string[] = []
    root.walkAtRules('keyframes', rule => { keyframes.push(rule.params) })
    expect(keyframes).toContain('session-spin-session-test')
    expect(compiled.code).toContain('rotate(360deg)')
  })

  it('exempts processing spinners from workspace reduced-motion resets', () => {
    let resets = 0
    postcss.parse(workspace).walkAtRules('media', media => {
      if (!media.params.includes('prefers-reduced-motion: reduce')) return
      media.walkRules(rule => {
        rule.walkDecls('animation', declaration => {
          if (declaration.value !== 'none') return
          resets++
          for (const selector of rule.selectors) {
            // Pseudo-elements may remain static; the spinner element must not.
            if (selector.includes('::')) continue
            expect(selector).toContain(':not(.session-spinner)')
          }
        })
      })
    })
    expect(resets).toBeGreaterThan(0)
  })
})

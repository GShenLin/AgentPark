import { describe, expect, it, vi } from 'vitest'
import { createRenderer, effectScope, nextTick, ref } from 'vue'
import * as Vue from 'vue'
import { compile } from '@vue/compiler-dom'
import { compileScript, parse } from '@vue/compiler-sfc'
import { readFileSync } from 'node:fs'
import { transformSync } from 'esbuild'
import { fileMentionNodeTypes } from '../src/fileMentions'
import LiveActivityBlocks from '../src/components/LiveActivityBlocks.vue'
import { useAcpSlashCommands } from '../src/composables/useAcpSlashCommands'

const mocks = vi.hoisted(() => ({
  getAcpSessionState: vi.fn(),
}))

vi.mock('../src/acpSessionApi', () => ({
  getAcpSessionState: mocks.getAcpSessionState,
}))

function attachRender(component: any, relPath: string, id: string) {
  const { descriptor } = parse(readFileSync(new URL(relPath, import.meta.url), 'utf8'))
  const { code } = compile(descriptor.template!.content, {
    mode: 'function',
    prefixIdentifiers: true,
    bindingMetadata: compileScript(descriptor, { id }).bindings,
  })
  const jsCode = transformSync(code, { loader: 'ts' }).code
  component.render = new Function('Vue', jsCode)(Vue)
}

attachRender(LiveActivityBlocks, '../src/components/LiveActivityBlocks.vue', 'live-activity-acp-test')

type HostNode = {
  type: string
  props: Record<string, any>
  text?: string
  children: HostNode[]
  parent: HostNode | null
}

function makeTestRenderer() {
  const mk = (type: string, props: Record<string, any> = {}, text = ''): HostNode => ({
    type, props, text, children: [], parent: null,
  })
  const insert = (child: HostNode, parent: HostNode, anchor: HostNode | null = null) => {
    child.parent = parent
    const idx = anchor ? parent.children.indexOf(anchor) : -1
    if (idx >= 0) parent.children.splice(idx, 0, child)
    else parent.children.push(child)
  }
  const remove = (child: HostNode) => {
    if (!child.parent) return
    const idx = child.parent.children.indexOf(child)
    if (idx >= 0) child.parent.children.splice(idx, 1)
    child.parent = null
  }
  const renderer = createRenderer<HostNode, HostNode>({
    createElement: type => mk(type),
    createText: text => mk('#text', {}, text),
    createComment: text => mk('#comment', {}, text),
    setText: (el, text) => { el.text = text },
    setElementText: (el, text) => { el.children = text ? [mk('#text', {}, text)] : [] },
    insert,
    remove,
    patchProp: (el, key, _prev, next) => { el.props[key] = next },
    parentNode: node => node.parent,
    nextSibling: node => {
      if (!node.parent) return null
      const idx = node.parent.children.indexOf(node)
      return idx >= 0 ? node.parent.children[idx + 1] ?? null : null
    },
  })
  const walk = (node: HostNode): HostNode[] => [node, ...node.children.flatMap(walk)]
  const textContent = (node: HostNode): string =>
    node.type === '#text' ? (node.text ?? '') : node.children.map(textContent).join('')
  return { mk, renderer, walk, textContent }
}

describe('ACP session features', () => {
  it('enables workspace file mentions for acp_agent_node', () => {
    expect(fileMentionNodeTypes.has('acp_agent_node')).toBe(true)
  })

  it('does not render an inline ACP controls bar above the session composer', () => {
    const chatSource = readFileSync(new URL('../src/components/NodeSessionChat.vue', import.meta.url), 'utf8')
    expect(chatSource).not.toContain('AcpSessionControlsBar')
  })

  it('only renders CliSessionPicker after supported session state is confirmed', () => {
    const chatSource = readFileSync(new URL('../src/components/NodeSessionChat.vue', import.meta.url), 'utf8')
    expect(chatSource).toContain('const showCliSessionPicker = computed(() => props.active && !!cliSessionState.value?.supported)')
  })

  it('renders ACP plan entries cleanly in LiveActivityBlocks', () => {
    const { mk, renderer, walk, textContent } = makeTestRenderer()
    const root = mk('root')
    const app = renderer.createApp(LiveActivityBlocks, {
      blocks: [
        {
          id: 'plan:current',
          type: 'plan',
          label: 'Plan',
          status: 'in_progress',
          details: {
            entries: [
              { content: 'Inspect files', status: 'completed', priority: 'high' },
              { content: 'Patch adapter', status: 'in_progress', priority: 'medium' },
            ],
          },
        },
      ],
    })
    app.provide(Vue.ssrContextKey, { modules: new Set() })
    app.mount(root)
    const nodes = walk(root)
    const items = nodes.filter(n => n.type === 'li')
    expect(items).toHaveLength(2)
    expect(String(items[0]!.props.class)).toContain('plan-status-completed')
    expect(textContent(items[0]!)).toContain('Inspect files')
    expect(textContent(items[1]!)).toContain('Patch adapter')
    app.unmount()
  })

  it('loads and refreshes ACP slash commands without an inline controls bar', async () => {
    mocks.getAcpSessionState.mockReset()
    mocks.getAcpSessionState
      .mockResolvedValueOnce({
        target_id: 'opencode',
        session_id: '',
        controls: [],
        commands: [{ name: 'compact', description: 'Compact context' }],
        selections: {},
      })
      .mockResolvedValueOnce({
        target_id: 'opencode',
        session_id: 's1',
        controls: [],
        commands: [
          { name: 'compact', description: 'Compact context' },
          { name: 'review', description: 'Review diff' },
        ],
        selections: {},
      })
      .mockResolvedValueOnce({
        target_id: 'opencode',
        session_id: 's2',
        controls: [],
        commands: [{ name: 'help', description: 'Show help' }],
        selections: {},
      })

    const enabled = ref(true)
    const running = ref(false)
    const nativeSessionId = ref('')
    const scope = effectScope()
    const commands = scope.run(() => useAcpSlashCommands({
      getTarget: () => ({ graphId: 'default', nodeId: 'acp-1' }),
      getSessionId: () => 'default',
      isEnabled: () => enabled.value,
      isRunning: () => running.value,
      getRefreshKey: () => nativeSessionId.value,
    }))!

    await nextTick(); await nextTick()
    expect(mocks.getAcpSessionState).toHaveBeenNthCalledWith(
      1,
      { graphId: 'default', nodeId: 'acp-1' },
      'default',
      expect.objectContaining({ refresh: true }),
    )
    expect(commands.value).toEqual([{ name: 'compact', description: 'Compact context' }])

    running.value = true
    await nextTick()
    running.value = false
    await nextTick(); await nextTick()
    expect(commands.value).toEqual([
      { name: 'compact', description: 'Compact context' },
      { name: 'review', description: 'Review diff' },
    ])

    nativeSessionId.value = 's2'
    await nextTick(); await nextTick()
    expect(commands.value).toEqual([{ name: 'help', description: 'Show help' }])

    enabled.value = false
    await nextTick()
    expect(commands.value).toEqual([])
    scope.stop()
  })
})

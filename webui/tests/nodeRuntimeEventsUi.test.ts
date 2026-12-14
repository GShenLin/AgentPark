// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createApp, defineComponent, h, nextTick, ref, type App } from 'vue'
import {
  applyRuntimeEventConfig,
  listAgentProfiles,
  listGraphs,
  listNodeInstanceConfigs,
  loadRuntimeEventConfig,
  loadRuntimeEventSchema,
  type RuntimeEventConfig,
  type RuntimeEventRule,
} from '../src/api'
import FormSelect from '../src/components/FormSelect.vue'
import NodeEventDeliveryFields from '../src/components/agent-board/NodeEventDeliveryFields.vue'
import NodeRuntimeEventsSection from '../src/components/agent-board/NodeRuntimeEventsSection.vue'
import { setLocale, t } from '../src/i18n'

vi.mock('../src/api', async importOriginal => ({
  ...await importOriginal<object>(),
  listGraphs: vi.fn(),
  listNodeInstanceConfigs: vi.fn(),
  loadRuntimeEventConfig: vi.fn(),
  loadRuntimeEventSchema: vi.fn(),
  listAgentProfiles: vi.fn(),
  applyRuntimeEventConfig: vi.fn(),
}))

let app: App | undefined

function mountApp(instance: App) {
  app = instance
  document.body.innerHTML = '<div id="mount"></div>'
  app.mount('#mount')
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(r => { resolve = r })
  return { promise, resolve }
}

beforeEach(() => {
  setLocale('zh-CN')
})

afterEach(() => {
  app?.unmount()
  app = undefined
  document.body.innerHTML = ''
  setLocale('zh-CN')
  vi.resetAllMocks()
})

test('FormSelect keeps the bound option selected after async slot option replacement even without prop changes', async () => {
  const options = ref<Array<{ id: string; label: string }>>([])
  const selected = ref('node-b')

  const Harness = defineComponent({
    setup() {
      return () => h(FormSelect, { modelValue: selected.value }, {
        default: () => [
          !options.value.some(item => item.id === selected.value)
            ? h('option', { value: selected.value }, selected.value)
            : null,
          ...options.value.map(item => h('option', { key: item.id, value: item.id }, item.label)),
        ],
      })
    },
  })

  mountApp(createApp(Harness))
  const select = document.querySelector<HTMLSelectElement>('select')!
  expect(select.value).toBe('node-b')

  options.value = [
    { id: 'node-a', label: 'Agent A' },
    { id: 'node-b', label: 'Agent B' },
    { id: 'node-c', label: 'Agent C' },
  ]
  await nextTick()

  expect(select.value).toBe('node-b')
  expect(select.selectedIndex).toBe(1)
  expect(select.options[select.selectedIndex]?.textContent).toBe('Agent B')
})

test('NodeEventDeliveryFields syncs async target options, highlights save states, and preserves unsaved drafts across sibling saves', async () => {
  const pendingGraphs = deferred<Array<{ id: string; name: string }>>()
  const pendingNodes = deferred<{ nodes: Array<{ node_id: string; type_id: string; DisplayName: string }> }>()
  vi.mocked(listGraphs).mockImplementation(() => pendingGraphs.promise as never)
  vi.mocked(listNodeInstanceConfigs).mockImplementation(() => pendingNodes.promise as never)

  const rule = ref<RuntimeEventRule>({
    action: 'node.send',
    target: 'target-b',
    enabled: true,
    params: { graph_id: 'graph-2', mode: 'message', message: 'review code', include_persisted: true },
  })
  const savedPatches: Array<Partial<RuntimeEventRule>> = []

  mountApp(createApp({
    render: () => h(NodeEventDeliveryFields, {
      graphId: 'graph-1',
      nodeId: 'source-node',
      event: 'WorkPersisted',
      rule: rule.value,
      disabled: false,
      onSave: (patch: Partial<RuntimeEventRule>) => savedPatches.push(patch),
    }),
  }))

  pendingGraphs.resolve([
    { id: 'graph-1', name: 'Graph One' },
    { id: 'graph-2', name: 'Graph Two' },
  ])
  pendingNodes.resolve({
    nodes: [
      { node_id: 'target-a', type_id: 'agent_node', DisplayName: 'Agent A' },
      { node_id: 'target-b', type_id: 'agent_node', DisplayName: 'Doc Writer' },
    ],
  })

  const selects = () => [...document.querySelectorAll<HTMLSelectElement>('.delivery-fields select')]
  const saveButton = () => document.querySelector<HTMLButtonElement>('.delivery-fields button')!
  const textarea = () => document.querySelector<HTMLTextAreaElement>('.delivery-fields textarea')!

  await vi.waitFor(() => expect(selects()[2]?.disabled).toBe(false))
  expect(selects()[0]!.value).toBe('graph-2')
  expect(selects()[0]!.options[selects()[0]!.selectedIndex]?.textContent).toBe('Graph Two')
  expect(selects()[2]!.value).toBe('target-b')
  expect(selects()[2]!.options[selects()[2]!.selectedIndex]?.textContent).toBe('Doc Writer')

  // Saved rule without edits disables save and uses non-primary button.
  expect(saveButton().disabled).toBe(true)
  expect(saveButton().textContent?.trim()).toBe(t('nodeUi.nodeSendSave'))
  expect(saveButton().classList.contains('primary')).toBe(false)

  // Editing marks the rule dirty and enables the primary save button.
  textarea().value = 'unsaved draft instructions'
  textarea().dispatchEvent(new Event('input', { bubbles: true }))
  await nextTick()
  expect(saveButton().disabled).toBe(false)
  expect(saveButton().classList.contains('primary')).toBe(true)

  // Sibling save clones the config and replaces props.rule with identical persisted fields.
  rule.value = {
    action: 'node.send',
    target: 'target-b',
    enabled: true,
    params: { graph_id: 'graph-2', mode: 'message', message: 'review code', include_persisted: true },
  }
  await nextTick()
  expect(textarea().value).toBe('unsaved draft instructions')
  expect(saveButton().disabled).toBe(false)

  // Real persisted rule updates still reset the form to the new saved values.
  rule.value = {
    action: 'node.send',
    target: 'target-a',
    enabled: true,
    params: { graph_id: 'graph-2', mode: 'message', message: 'persisted update', include_persisted: false },
  }
  await nextTick()
  expect(textarea().value).toBe('persisted update')
  expect(selects()[2]!.value).toBe('target-a')
  expect(saveButton().disabled).toBe(true)

  // Unconfigured rule uses "Save and enable" and emits enabled: true.
  rule.value = { action: 'node.send', target: '', enabled: false, params: { graph_id: 'graph-2', mode: 'message' } }
  await nextTick()
  expect(saveButton().textContent?.trim()).toBe(t('nodeUi.nodeSendSaveAndEnable'))
  expect(saveButton().disabled).toBe(true)

  selects()[2]!.value = 'target-b'
  selects()[2]!.dispatchEvent(new Event('change', { bubbles: true }))
  textarea().value = 'new target task'
  textarea().dispatchEvent(new Event('input', { bubbles: true }))
  await nextTick()
  expect(saveButton().disabled).toBe(false)
  expect(saveButton().classList.contains('primary')).toBe(true)

  saveButton().click()
  expect(savedPatches).toEqual([{
    target: 'target-b',
    params: { graph_id: 'graph-2', mode: 'message', message: 'new target task', include_persisted: false },
    enabled: true,
  }])
})

test('NodeRuntimeEventsSection displays inline config hint for unconfigured node.send and keeps sibling drafts intact', async () => {
  const initialConfig: RuntimeEventConfig = {
    schema_version: 1,
    enabled: true,
    rules: {
      WorkPersisted: {
        default: {
          'source-node': [
            {
              action: 'node.send',
              target: 'target-a',
              enabled: true,
              params: { graph_id: 'default', mode: 'message', message: 'check code', include_persisted: true },
            },
            {
              action: 'node.send',
              target: '',
              enabled: false,
              params: { graph_id: 'default', mode: 'message', message: '', include_persisted: false },
            },
          ],
        },
      },
    },
    context_producers: {},
    notice_writers: {},
    receiver_groups: {},
    context_policy: {},
  }
  vi.mocked(loadRuntimeEventConfig).mockResolvedValue({ config: initialConfig, path: 'config/events.json' } as never)
  vi.mocked(loadRuntimeEventSchema).mockResolvedValue({
    events: ['OnInput', 'WorkPersisted'],
    actions: ['context.append_file', 'node.dispatch', 'node.send'],
    context_roles: ['developer', 'system', 'user', 'assistant'],
  } as never)
  vi.mocked(listAgentProfiles).mockResolvedValue([])
  vi.mocked(listGraphs).mockResolvedValue([{ id: 'default', name: 'default' }] as never)
  vi.mocked(listNodeInstanceConfigs).mockResolvedValue({
    nodes: [
      { node_id: 'source-node', type_id: 'acp_agent_node', DisplayName: 'ACP Agent' },
      { node_id: 'target-a', type_id: 'agent_node', DisplayName: '代码审查' },
      { node_id: 'target-b', type_id: 'agent_node', DisplayName: '文档梳理' },
    ],
  } as never)
  vi.mocked(applyRuntimeEventConfig).mockResolvedValue({ ok: true, errors: [], warnings: [] } as never)

  mountApp(createApp(NodeRuntimeEventsSection, {
    node: { id: 'source-node' },
    graphId: 'default',
  }))

  await vi.waitFor(() => expect(document.querySelectorAll('.handler-row')).toHaveLength(2))
  const rows = () => [...document.querySelectorAll<HTMLElement>('.handler-row')]
  await vi.waitFor(() => {
    const secondTarget = rows()[1]!.querySelectorAll<HTMLSelectElement>('.delivery-fields select')[2]!
    expect(secondTarget.disabled).toBe(false)
  })

  // First handler is configured & enabled (no hint); second is unconfigured & shows visible hint next to disabled checkbox.
  expect(rows()[0]!.querySelector('.handler-config-hint')).toBeNull()
  expect(rows()[1]!.querySelector('.handler-config-hint')?.textContent?.trim()).toBe(t('nodeUi.nodeSendConfigure'))
  const enableCheckboxes = rows().map(row => row.querySelector<HTMLInputElement>('.handler-enabled input[type="checkbox"]')!)
  expect(enableCheckboxes[0]!.disabled).toBe(false)
  expect(enableCheckboxes[1]!.disabled).toBe(true)

  // Start typing an unsaved draft in handler #2, then toggle handler #1's enabled checkbox.
  const secondTextarea = rows()[1]!.querySelector<HTMLTextAreaElement>('.delivery-fields textarea')!
  secondTextarea.value = 'write docs'
  secondTextarea.dispatchEvent(new Event('input', { bubbles: true }))
  await nextTick()

  enableCheckboxes[0]!.checked = false
  enableCheckboxes[0]!.dispatchEvent(new Event('change', { bubbles: true }))
  await vi.waitFor(() => expect(applyRuntimeEventConfig).toHaveBeenCalledTimes(1))
  await nextTick()

  // Handler #2's unsaved draft survives saving handler #1.
  expect(rows()[1]!.querySelector<HTMLTextAreaElement>('.delivery-fields textarea')!.value).toBe('write docs')
})

test('NodeRuntimeEventsSection supports only_when_files_changed on WorkPersisted handlers and blocks switching event while enabled', async () => {
  const initialConfig: RuntimeEventConfig = {
    schema_version: 1,
    enabled: true,
    rules: {
      WorkPersisted: {
        default: {
          'source-node': [
            {
              action: 'node.send',
              target: 'target-a',
              enabled: true,
              only_when_files_changed: false,
              params: { graph_id: 'default', mode: 'message', message: 'check code', include_persisted: false },
            },
          ],
        },
      },
    },
    context_producers: {},
    notice_writers: {},
    receiver_groups: {},
    context_policy: {},
  }
  vi.mocked(loadRuntimeEventConfig).mockResolvedValue({ config: initialConfig, path: 'config/events.json' } as never)
  vi.mocked(loadRuntimeEventSchema).mockResolvedValue({
    events: ['OnInput', 'WorkPersisted'],
    actions: ['context.append_file', 'node.dispatch', 'node.send'],
    context_roles: ['developer', 'system', 'user', 'assistant'],
  } as never)
  vi.mocked(listAgentProfiles).mockResolvedValue([])
  vi.mocked(listGraphs).mockResolvedValue([{ id: 'default', name: 'default' }] as never)
  vi.mocked(listNodeInstanceConfigs).mockResolvedValue({
    nodes: [
      { node_id: 'source-node', type_id: 'agent_node', DisplayName: 'Coder' },
      { node_id: 'target-a', type_id: 'agent_node', DisplayName: 'Reviewer' },
    ],
  } as never)
  vi.mocked(applyRuntimeEventConfig).mockResolvedValue({ ok: true, errors: [], warnings: [] } as never)

  const errors: string[] = []
  mountApp(createApp(NodeRuntimeEventsSection, {
    node: { id: 'source-node' },
    graphId: 'default',
    onError: (msg: string) => { if (msg) errors.push(msg) },
  }))

  await vi.waitFor(() => expect(document.querySelectorAll('.handler-row')).toHaveLength(1))
  const conditionCheckbox = document.querySelector<HTMLInputElement>('.handler-condition input[type="checkbox"]')!
  expect(conditionCheckbox).not.toBeNull()
  expect(conditionCheckbox.checked).toBe(false)

  conditionCheckbox.checked = true
  conditionCheckbox.dispatchEvent(new Event('change', { bubbles: true }))
  await vi.waitFor(() => expect(applyRuntimeEventConfig).toHaveBeenCalledTimes(1))
  const savedConfig = vi.mocked(applyRuntimeEventConfig).mock.calls[0]![0] as RuntimeEventConfig
  expect(savedConfig.rules.WorkPersisted?.default?.['source-node']?.[0]?.only_when_files_changed).toBe(true)

  // Attempting to switch WorkPersisted -> OnInput while only_when_files_changed is enabled reports an error.
  const eventSelect = document.querySelector<HTMLSelectElement>('.event-column select')!
  eventSelect.value = 'OnInput'
  eventSelect.dispatchEvent(new Event('change', { bubbles: true }))
  await nextTick()
  expect(errors).toContain(t('nodeUi.removeFilesChangedFilter'))
  expect(applyRuntimeEventConfig).toHaveBeenCalledTimes(1)
})

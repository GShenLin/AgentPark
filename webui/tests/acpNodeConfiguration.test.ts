// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { createApp, h, nextTick, ref, type App } from 'vue'
import { getNodeTemplate } from '../src/api'
import { discoverAcp, listAcpTargets, type AcpConfig, type AcpField } from '../src/harnessApi'
import CanvasContextMenu from '../src/components/agent-board/CanvasContextMenu.vue'
import NodeConfigSection from '../src/components/agent-board/NodeConfigSection.vue'
import AcpConfigFields from '../src/components/agent-board/AcpConfigFields.vue'
import { supportsNodeSessions } from '../src/nodeSessionSupport'
import { AgentBoardKey, type AgentBoardContext, type NodeCard } from '../src/components/agent-board/context'

vi.mock('../src/api', async importOriginal => ({ ...await importOriginal<object>(), getNodeTemplate: vi.fn() }))
vi.mock('../src/harnessApi', () => ({ discoverAcp: vi.fn(), listAcpTargets: vi.fn() }))
vi.mock('../src/composables/useGlobalState', () => ({ useGlobalState: () => ({
  providers: ref([]), availableTools: ref([]), currentGraphWorkingPath: ref(''),
}) }))
vi.mock('../src/components/agent-board/NodeMemorySettings.vue', () => ({default: {render: () => null}}))
vi.mock('../src/components/agent-board/NodeRuntimeEventsFieldGroup.vue', () => ({default: {render: () => null}}))
vi.mock('../src/components/agent-board/NodeNoteField.vue', () => ({default: {render: () => null}}))
vi.mock('../src/components/agent-board/NodeProfileLoadControl.vue', () => ({default: {render: () => null}}))

const typeId = 'acp_agent_node'
const cfg = (target = 'runtime-a', selections = {}): AcpConfig => ({target, selections})
const options = (...values: string[]) => values.map(value => ({value, label: `Label ${value}`}))
const targets = options('runtime-a', 'runtime-b').map(target => ({...target, status: 'ready' as const, error: ''}))
function field(id: string, current: string, ...choices: string[]): AcpField {
  return {id, label: id, current, options: options(...choices)}
}
const model = (v: string) => field('model', v, 'alpha', 'beta')
const initial = {fields: [model('alpha'), field('effort', 'medium', 'medium', 'deep')]}
const changed = {fields: [model('beta'), field('style', 'brief', 'brief', 'long')]}
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(r => { resolve = r })
  return {promise, resolve}
}
let app: App | undefined
function mountApp(a: App) {
  app = a
  document.body.innerHTML = '<div id="app"><div id="mount"></div></div>'
  app.mount('#mount')
}
afterEach(() => { app?.unmount(); app = undefined; document.body.innerHTML = ''; vi.resetAllMocks() })
const selects = () => [...document.querySelectorAll<HTMLSelectElement>('.acp-fields select')]
const values = () => selects().map(s => s.value)
function choose(i: number, v: string) {
  const s = selects()[i]; s.value = v; s.dispatchEvent(new Event('change', {bubbles:true}))
}
const discover = vi.mocked(discoverAcp)
const listTargets = vi.mocked(listAcpTargets)
beforeEach(() => { listTargets.mockResolvedValue({targets}) })

test('canvas waits for discovery, saves negotiated controls and the node settings reopen them', async () => {
  vi.mocked(getNodeTemplate).mockResolvedValue({type_id: typeId, name: 'ACP Agent',
    schema: {acp_config: {type:'json'}, approval_mode: {type:'select',options:options('interactive','yolo')}}, fields: {acp_config:cfg(),approval_mode:'interactive'}})
  const pending = deferred<typeof initial>()
  discover.mockImplementationOnce(() => pending.promise).mockResolvedValueOnce(changed).mockResolvedValueOnce(changed)
  const createNodeAtPosition = vi.fn().mockResolvedValue(undefined)
  const board = {availableNodes: ref([{id:typeId,name:'ACP Agent'}]), currentGraphId:ref('default'), lastError:ref(null),
    createNodeAtPosition, refreshNodeConfig:vi.fn().mockResolvedValue(undefined), nodeNotes:ref({}), setNodeFields:vi.fn()}
  const menu = ref<InstanceType<typeof CanvasContextMenu>>()
  const provideBoard = (a: App) => a.provide(AgentBoardKey, board as unknown as AgentBoardContext)
  mountApp(provideBoard(createApp({render: () => h(CanvasContextMenu, {ref:menu})})))
  menu.value!.openAt({x:30,y:40}); await nextTick()
  document.querySelector<HTMLButtonElement>(`button[title="${typeId}"]`)!.click()
  const create = () => document.querySelector<HTMLButtonElement>('.node-create-actions button:last-child')!
  await vi.waitFor(() => expect(discover).toHaveBeenCalledWith(cfg(), undefined))
  expect(create().disabled).toBe(true); create().click(); expect(createNodeAtPosition).not.toHaveBeenCalled()
  pending.resolve(initial)
  await vi.waitFor(() => expect(values()).toEqual(['runtime-a','alpha','medium']))
  choose(1, 'beta')
  await vi.waitFor(() => expect(values()).toEqual(['runtime-a','beta','brief']))
  expect(discover).toHaveBeenCalledWith(cfg(), ['model','beta'])
  const policy = document.querySelector<HTMLOptionElement>('option[value=yolo]')!.parentElement as HTMLSelectElement
  expect(policy.value).toBe('interactive')
  policy.value = 'yolo'; policy.dispatchEvent(new Event('change', {bubbles:true})); await nextTick()
  create().click()
  await vi.waitFor(() => expect(createNodeAtPosition).toHaveBeenCalledTimes(1))
  const saved = JSON.parse(JSON.stringify(createNodeAtPosition.mock.calls[0][3]))
  expect(saved.approval_mode).toBe('yolo')
  expect(saved.acp_config).toEqual(cfg('runtime-a', {model:'beta',style:'brief'}))
  app!.unmount(); app = undefined
  const node = {id:'created',typeId,name:'Created'} as NodeCard
  mountApp(provideBoard(createApp({render: () => h(NodeConfigSection, {node,
    config:{node_id:node.id,type_id:typeId,...saved}, providers:[],availableTools:[]})})))
  await vi.waitFor(() => expect(values()).toEqual(['runtime-a','beta','brief']))
  expect(discover).toHaveBeenLastCalledWith(saved.acp_config, undefined)
  expect(board.setNodeFields).not.toHaveBeenCalled()
})

function mountEditor(start: AcpConfig) {
  const value = ref(start), ready = vi.fn(), change = vi.fn((v: AcpConfig) => {value.value = v})
  mountApp(createApp({render: () => h(AcpConfigFields, {value:value.value, onReady:ready, onChange:change})}))
  return {value,ready,change}
}

const refresh = () => document.querySelector<HTMLButtonElement>('.acp-target-status button')!
test('a new node offers newly installed DeepSeek after refresh without launching it until selected', async () => {
  const deepseek = {value:'deepseek_harness', label:'DeepSeek Harness', status:'ready' as const, error:''}
  listTargets.mockResolvedValueOnce({targets: []}).mockResolvedValueOnce({targets: [deepseek]})
  discover.mockResolvedValueOnce(initial)
  const {value, ready} = mountEditor(cfg(''))
  await vi.waitFor(() => expect(refresh().disabled).toBe(false))
  expect(selects()[0].disabled).toBe(true)
  expect(ready).toHaveBeenLastCalledWith(false)
  refresh().click()
  await vi.waitFor(() => expect(selects()[0].disabled).toBe(false))
  expect([...selects()[0].options].map(option => option.value)).toEqual(['', 'deepseek_harness'])
  expect(discover).not.toHaveBeenCalled()
  choose(0, 'deepseek_harness')
  await vi.waitFor(() => expect(value.value).toEqual(cfg('deepseek_harness')))
  expect(discover).toHaveBeenCalledWith(cfg('deepseek_harness'), undefined)
  expect(ready).toHaveBeenLastCalledWith(true)
})

test('list errors can be retried without replacing or launching a missing saved target', async () => {
  listTargets.mockRejectedValueOnce(new Error('network offline')).mockResolvedValueOnce({targets})
  const saved = cfg('removed', {model:'keep'})
  const {value, change, ready} = mountEditor(saved)
  await vi.waitFor(() => expect(document.querySelector('[role=alert]')?.textContent).toContain('network offline'))
  refresh().click()
  await vi.waitFor(() => expect(selects()[0].disabled).toBe(false))
  expect(values()).toEqual(['removed'])
  expect([...selects()[0].options].find(option => option.value === 'removed')?.disabled).toBe(true)
  expect(value.value).toEqual(saved)
  expect(change).not.toHaveBeenCalled()
  expect(discover).not.toHaveBeenCalled()
  expect(ready).toHaveBeenLastCalledWith(false)
})

test('failed selection is not applied; retry repeats the exact edit and updates dependent dropdowns', async () => {
  discover.mockResolvedValueOnce(initial).mockRejectedValueOnce(new Error('runtime unavailable')).mockResolvedValueOnce(changed)
  const {ready,change} = mountEditor(cfg())
  await vi.waitFor(() => expect(values()).toHaveLength(3)); choose(1, 'beta')
  await vi.waitFor(() => expect(document.querySelector('[role=alert]')?.textContent).toContain('runtime unavailable'))
  expect(values()).toEqual(['runtime-a']); expect(ready).toHaveBeenLastCalledWith(false); expect(change).not.toHaveBeenCalled()
  document.querySelector<HTMLButtonElement>('[role=alert] button')!.click()
  await vi.waitFor(() => expect(values()).toEqual(['runtime-a','beta','brief']))
  expect(discover.mock.calls.slice(1)).toEqual([[cfg(),['model','beta']], [cfg(),['model','beta']]])
  expect(ready).toHaveBeenLastCalledWith(true)
})
test('retired saved values require explicit reset; changing target never copies the previous controls', async () => {
  discover.mockRejectedValueOnce(new Error('retired choice')).mockResolvedValueOnce(initial).mockResolvedValueOnce(changed)
  const {value,change} = mountEditor(cfg('runtime-a',{model:'obsolete'}))
  await vi.waitFor(() => expect(document.querySelector('[role=alert]')).not.toBeNull())
  expect(change).not.toHaveBeenCalled()
  document.querySelector<HTMLButtonElement>('[role=alert] button:last-child')!.click()
  await vi.waitFor(() => expect(value.value).toEqual(cfg())); choose(0, 'runtime-b')
  await vi.waitFor(() => expect(values()).toEqual(['runtime-b','beta','brief']))
  expect(value.value).toEqual(cfg('runtime-b')); expect(discover.mock.calls).toHaveLength(3)
})
test('external A → B → A changes ignore a late B response', async () => {
  const b = deferred<typeof changed>()
  discover.mockResolvedValueOnce(initial).mockReturnValueOnce(b.promise).mockResolvedValueOnce(initial)
  const {value,change} = mountEditor(cfg()); await vi.waitFor(() => expect(values()).toHaveLength(3))
  value.value = cfg('runtime-b'); await nextTick(); value.value = cfg()
  await vi.waitFor(() => expect(values()).toEqual(['runtime-a','alpha','medium']))
  b.resolve(changed); await b.promise; await nextTick()
  expect(values()).toEqual(['runtime-a','alpha','medium']); expect(change).not.toHaveBeenCalled()
})

test('supportsNodeSessions enables multi-session UI for acp_agent_node', () => {
  expect(supportsNodeSessions('acp_agent_node')).toBe(true)
  expect(supportsNodeSessions('agent_node')).toBe(true)
  expect(supportsNodeSessions('codex_node')).toBe(true)
})

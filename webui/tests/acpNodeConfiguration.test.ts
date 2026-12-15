// @vitest-environment happy-dom
import { beforeEach, expect, test, vi } from 'vitest'
import { createApp, h, nextTick, ref, type App } from 'vue'
import { getNodeTemplate } from '../src/api'
import { setLocale, useI18n } from '../src/i18n'
import { discoverAcp, listAcpTargets } from '../src/harnessApi'
import CanvasContextMenu from '../src/components/agent-board/CanvasContextMenu.vue'
import NodeConfigSection from '../src/components/agent-board/NodeConfigSection.vue'
import {
  cfg, choose, deferred, field, mountApp, mountEditor, nativeTarget, openTargets,
  options, scanning, selects, unmountApp, values,
} from './acpNodeEditor'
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
const targets = options('runtime-a', 'runtime-b').map(target => ({...target, status: 'ready' as const, error: ''}))
const model = (v: string) => field('model', v, 'alpha', 'beta')
const initial = {fields: [model('alpha'), field('effort', 'medium', 'medium', 'deep')]}
const changed = {fields: [model('beta'), field('style', 'brief', 'brief', 'long')]}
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
  unmountApp()
  const node = {id:'created',typeId,name:'Created'} as NodeCard
  mountApp(provideBoard(createApp({render: () => h(NodeConfigSection, {node,
    config:{node_id:node.id,type_id:typeId,...saved}, providers:[],availableTools:[]})})))
  await vi.waitFor(() => expect(values()).toEqual(['runtime-a','beta','brief']))
  expect(discover).toHaveBeenLastCalledWith(saved.acp_config, undefined)
  expect(board.setNodeFields).not.toHaveBeenCalled()
})

test('choosing AgentPark goes straight to model settings without selecting a project or another agent', async () => {
  const mode = field('mode', 'default', 'default', 'plan')
  listTargets.mockResolvedValue({targets: [nativeTarget]})
  discover.mockResolvedValueOnce({fields:[model('alpha'), mode]})
    .mockResolvedValueOnce({fields:[model('beta'), mode, field('thinking','enabled','enabled','disabled')]})
  const {value, ready} = mountEditor(cfg(''))
  await vi.waitFor(() => expect(selects()[0].options.length).toBe(2))
  expect(selects()[0].options[1].disabled).toBe(false)
  expect(discover).not.toHaveBeenCalled()
  choose(0, 'agentpark')
  await vi.waitFor(() => expect(values()).toEqual(['agentpark','alpha','default']))
  expect(discover).toHaveBeenCalledWith(cfg('agentpark'), undefined)
  expect(value.value).toEqual(cfg('agentpark'))
  expect(ready).toHaveBeenLastCalledWith(true)
  choose(1, 'beta')
  await vi.waitFor(() => expect(values()).toEqual(['agentpark','beta','default','enabled']))
  expect(discover).toHaveBeenLastCalledWith(cfg('agentpark'), ['model', 'beta'])
  expect(value.value).toEqual(cfg('agentpark', {model:'beta', mode:'default', thinking:'enabled'}))
})

test('native model and mode labels follow the locale while model identifiers and ACP values stay intact', async () => {
  const original = useI18n().locale.value
  const saved = cfg('agentpark', {model:'local/fast', mode:'plan'})
  listTargets.mockResolvedValue({targets:[nativeTarget, ...targets]})
  discover.mockResolvedValueOnce({fields:[
    field('model', 'local/fast', 'local/fast'), field('mode', 'plan', 'default', 'plan'),
  ]}).mockResolvedValueOnce({fields:[field('mode', 'plan', 'plan')]})
  try {
    setLocale('zh-CN')
    const {value,change} = mountEditor(saved)
    await vi.waitFor(() => expect(values()).toEqual(['agentpark','local/fast','plan']))
    expect(document.body.textContent).toContain('优先查询当前提供商')
    expect(document.body.textContent).toContain('模型')
    expect(document.body.textContent).toContain('协作模式')
    expect(selects()[1].options[0].textContent).toBe('Label local/fast')
    expect(selects()[2].options[1].textContent).toBe('规划')
    setLocale('en-US')
    await nextTick()
    expect(document.body.textContent).toContain('starting with the selected provider')
    expect(document.body.textContent).toContain('Collaboration mode')
    expect(selects()[2].options[1].textContent).toBe('Plan')
    expect(values()).toEqual(['agentpark','local/fast','plan'])
    expect(value.value).toEqual(saved)
    expect(change).not.toHaveBeenCalled()
    expect(discover).toHaveBeenCalledTimes(1)
    choose(0, 'runtime-a')
    await vi.waitFor(() => expect(values()).toEqual(['runtime-a','plan']))
    expect(selects()[1].options[0].textContent).toBe('Label plan')
  } finally {
    setLocale(original)
  }
})

test('opening an empty target list detects new installs without a separate button or launching an agent', async () => {
  const deepseek = {value:'deepseek_harness', label:'DeepSeek Harness', status:'ready' as const, error:''}
  listTargets.mockResolvedValueOnce({targets: []}).mockResolvedValueOnce({targets: [deepseek]})
  discover.mockResolvedValueOnce(initial)
  const {value, ready} = mountEditor(cfg(''))
  await vi.waitFor(() => expect(scanning()).toBe(false))
  expect(document.querySelector('.acp-target-status button')).toBeNull()
  expect(selects()[0].disabled).toBe(false)
  expect(ready).toHaveBeenLastCalledWith(false)
  openTargets('touch')
  await vi.waitFor(() => expect(selects()[0].options.length).toBe(2))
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
  expect(selects()[0].disabled).toBe(false)
  selects()[0].dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowDown', altKey:true}))
  await vi.waitFor(() => expect(selects()[0].options.length).toBe(4))
  expect(values()).toEqual(['removed'])
  expect([...selects()[0].options].find(option => option.value === 'removed')?.disabled).toBe(true)
  expect(value.value).toEqual(saved)
  expect(change).not.toHaveBeenCalled()
  expect(discover).not.toHaveBeenCalled()
  expect(ready).toHaveBeenLastCalledWith(false)
})

test('opening the target menu coalesces scans and leaves working options and selection intact', async () => {
  const later = deferred<{targets: typeof targets}>()
  listTargets.mockResolvedValueOnce({targets}).mockReturnValueOnce(later.promise)
  discover.mockResolvedValueOnce(initial)
  const saved = cfg('runtime-a', {model:'alpha',effort:'medium'})
  const {value, change, ready} = mountEditor(saved)
  await vi.waitFor(() => expect(values()).toEqual(['runtime-a','alpha','medium']))
  const target = selects()[0]
  target.focus()
  target.dispatchEvent(new PointerEvent('pointerdown', {button:2}))
  target.dispatchEvent(new KeyboardEvent('keydown', {key:'Tab'}))
  selects()[1].dispatchEvent(new PointerEvent('pointerdown', {button:0}))
  expect(listTargets).toHaveBeenCalledTimes(1)
  openTargets()
  openTargets()
  await nextTick()
  expect(scanning()).toBe(true)
  expect(target.disabled).toBe(false)
  expect(listTargets).toHaveBeenCalledTimes(2)
  expect(values()).toEqual(['runtime-a','alpha','medium'])
  expect(ready).toHaveBeenLastCalledWith(true)
  later.resolve({targets:[nativeTarget, ...targets]})
  await vi.waitFor(() => expect(target.options.length).toBe(4))
  expect(values()).toEqual(['runtime-a','alpha','medium'])
  expect(value.value).toEqual(saved)
  expect(change).not.toHaveBeenCalled()
  expect(discover).toHaveBeenCalledTimes(1)
})

test('a failed scan reports its error while keeping the last list and configured controls', async () => {
  listTargets.mockResolvedValueOnce({targets}).mockRejectedValueOnce(new Error('network offline'))
  discover.mockResolvedValueOnce(initial)
  const {change, ready} = mountEditor(cfg())
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openTargets()
  await vi.waitFor(() => expect(document.querySelector('[role=alert]')?.textContent).toContain('network offline'))
  expect(selects()[0].options.length).toBe(3)
  expect(values()).toEqual(['runtime-a','alpha','medium'])
  selects()[0].dispatchEvent(new KeyboardEvent('keydown', {key:' ', repeat:true}))
  expect(listTargets).toHaveBeenCalledTimes(2)
  selects()[0].dispatchEvent(new KeyboardEvent('keydown', {key:' '}))
  await vi.waitFor(() => expect(document.querySelector('[role=alert]')).toBeNull())
  expect(listTargets).toHaveBeenCalledTimes(3)
  expect(discover).toHaveBeenCalledTimes(1)
  expect(change).not.toHaveBeenCalled()
  expect(ready).toHaveBeenLastCalledWith(true)
})

test('removing and reinstalling the selected target revalidates its saved options without overwriting them', async () => {
  listTargets.mockResolvedValueOnce({targets}).mockResolvedValueOnce({targets:targets.slice(1)})
  discover.mockResolvedValue(initial)
  const saved = cfg('runtime-a',{model:'alpha'})
  const {value, ready, change} = mountEditor(saved)
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openTargets()
  await vi.waitFor(() => expect(ready).toHaveBeenLastCalledWith(false))
  expect(values()).toEqual(['runtime-a'])
  expect(selects()[0].selectedOptions[0].disabled).toBe(true)
  expect(discover).toHaveBeenCalledTimes(1)
  openTargets()
  await vi.waitFor(() => expect(values()).toEqual(['runtime-a','alpha','medium']))
  expect(ready).toHaveBeenLastCalledWith(true)
  expect(discover).toHaveBeenLastCalledWith(saved, undefined)
  expect(value.value).toEqual(saved)
  expect(change).not.toHaveBeenCalled()
})

test('a slow scan does not restart discovery or undo a newer choice', async () => {
  const later = deferred<{targets: typeof targets}>()
  listTargets.mockResolvedValueOnce({targets}).mockReturnValueOnce(later.promise)
  discover.mockResolvedValueOnce(initial).mockResolvedValueOnce(changed)
  const {value, change} = mountEditor(cfg())
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openTargets()
  choose(0, 'runtime-b')
  await vi.waitFor(() => expect(value.value).toEqual(cfg('runtime-b')))
  later.resolve({targets:targets.slice(1)})
  await vi.waitFor(() => expect(scanning()).toBe(false))
  expect(values()).toEqual(['runtime-b','beta','brief'])
  expect(change).toHaveBeenCalledTimes(1)
  expect(discover).toHaveBeenCalledTimes(2)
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

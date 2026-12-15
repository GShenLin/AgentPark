// @vitest-environment happy-dom
import { beforeEach, expect, test, vi } from 'vitest'
import { nextTick } from 'vue'
import { discoverAcp, listAcpTargets } from '../src/harnessApi'
import {
  getProviderLimitTestJob, startProviderModelDiscovery, type ProviderLimitTestResponse,
} from '../src/settingsApi'
import {
  cfg, choose, deferred, field, mountEditor, nativeTarget, openTargets, scanning, selects, values,
} from './acpNodeEditor'

vi.mock('../src/harnessApi', () => ({ discoverAcp: vi.fn(), listAcpTargets: vi.fn() }))
vi.mock('../src/settingsApi', async importOriginal => ({
  ...await importOriginal<object>(),
  startProviderModelDiscovery: vi.fn(),
  getProviderLimitTestJob: vi.fn(),
}))

const discover = vi.mocked(discoverAcp)
const start = vi.mocked(startProviderModelDiscovery)
const poll = vi.mocked(getProviderLimitTestJob)
const provider = 'GPT_Official'
const alpha = 'GPT_Official/alpha'
const beta = 'GPT_Official/beta'
const astra = 'GPT_Official/gpt-6.3-astra'
const initial = {fields:[field('model', alpha, alpha, beta), field('effort','medium','medium','deep')]}
const refreshed = {fields:[field('model', astra, alpha, beta, astra), field('mode','plan','plan')]}
const offered = () => Array.from(selects()[1].options, option => option.value)

function openModels(pointerType = 'mouse') {
  selects()[1].dispatchEvent(new PointerEvent('pointerdown', {pointerType, button:0}))
}

function finished(reason?: string): ProviderLimitTestResponse {
  return {
    ok:true, job:{kind:'model_refresh',job_id:'catalog',status:'finished'},
    result:{
      schema_version:4, generated_at:'', path:'ProviderLimit.json',
      providers:{[provider]:{
        provider_id:provider, type:'openai', model:'alpha', tested_at:'', features:{}, unsupported:{},
        available_model_ids:reason ? ['alpha','beta'] : ['alpha','beta','gpt-6.3-astra'],
        model_discovery:{supported:!reason, reason, source:'codex', tested_at:'2026-12-14 03:55:00'},
      }},
    },
  }
}

beforeEach(() => {
  vi.mocked(listAcpTargets).mockResolvedValue({targets:[nativeTarget]})
  start.mockResolvedValue(finished())
})

test('only a model menu open queries the provider and waits for the job before reading ACP options', async () => {
  const later = deferred<ProviderLimitTestResponse>()
  const running = finished()
  running.job.status = 'running'
  start.mockResolvedValueOnce(running)
  poll.mockReturnValueOnce(later.promise)
  discover.mockResolvedValueOnce(initial).mockResolvedValueOnce(initial).mockResolvedValueOnce(refreshed)
  const saved = cfg('agentpark', {model:alpha, effort:'medium'})
  const {value, change, ready} = mountEditor(saved)
  await vi.waitFor(() => expect(values()).toEqual(['agentpark',alpha,'medium']))
  selects()[2].dispatchEvent(new PointerEvent('pointerdown', {button:0}))
  selects()[1].dispatchEvent(new KeyboardEvent('keydown', {key:'Tab'}))
  expect(discover).toHaveBeenCalledTimes(1)
  openTargets()
  await vi.waitFor(() => expect(discover).toHaveBeenCalledTimes(2))
  await vi.waitFor(() => expect(scanning()).toBe(false))
  expect(start).not.toHaveBeenCalled()
  openModels()
  openModels('touch')
  await nextTick()
  expect(start).toHaveBeenCalledExactlyOnceWith(30, [provider])
  expect(listAcpTargets).toHaveBeenCalledTimes(2)
  expect(scanning()).toBe(true)
  expect(selects()[1].disabled).toBe(false)
  await vi.waitFor(() => expect(poll).toHaveBeenCalledExactlyOnceWith('catalog'), {timeout:2500})
  expect(discover).toHaveBeenCalledTimes(2)
  expect(offered()).toEqual([alpha,beta])
  later.resolve(finished())
  await vi.waitFor(() => expect(offered()).toContain(astra))
  expect(discover).toHaveBeenLastCalledWith(saved)
  expect(values()).toEqual(['agentpark',alpha,'medium'])
  expect(ready).toHaveBeenLastCalledWith(true)
  expect(value.value).toEqual(saved)
  expect(change).not.toHaveBeenCalled()
})

test('a finished job with a provider error keeps the previous models and keyboard reopen queries again', async () => {
  start.mockResolvedValueOnce(finished('catalog offline'))
  discover.mockResolvedValueOnce(initial).mockResolvedValueOnce(refreshed)
  const {change} = mountEditor(cfg('agentpark'))
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openModels('touch')
  await vi.waitFor(() => expect(document.querySelector('[role=alert]')?.textContent).toContain('catalog offline'))
  expect(start).toHaveBeenCalledExactlyOnceWith(30, [provider])
  expect(offered()).toEqual([alpha,beta])
  selects()[1].dispatchEvent(new KeyboardEvent('keydown', {key:'Enter'}))
  await vi.waitFor(() => expect(offered()).toContain(astra))
  expect(start).toHaveBeenCalledTimes(2)
  expect(document.querySelector('[role=alert]')).toBeNull()
  expect(change).not.toHaveBeenCalled()
})

test('a pending local target-menu read cannot block or overwrite an online model query', async () => {
  const local = deferred<typeof initial>()
  discover.mockResolvedValueOnce(initial).mockReturnValueOnce(local.promise).mockResolvedValue(refreshed)
  const {change} = mountEditor(cfg('agentpark'))
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openTargets()
  await vi.waitFor(() => expect(discover).toHaveBeenCalledTimes(2))
  expect(start).not.toHaveBeenCalled()
  openModels()
  await vi.waitFor(() => expect(offered()).toContain(astra))
  expect(start).toHaveBeenCalledExactlyOnceWith(30, [provider])
  local.resolve(initial)
  await local.promise
  await nextTick()
  expect(offered()).toContain(astra)
  openModels()
  await vi.waitFor(() => expect(start).toHaveBeenCalledTimes(2))
  expect(change).not.toHaveBeenCalled()
})

test('finishing the upstream request after another model was chosen does not reload old controls', async () => {
  const later = deferred<ProviderLimitTestResponse>()
  start.mockReturnValueOnce(later.promise)
  const changed = {fields:[field('model',beta,alpha,beta), field('style','brief','brief','long')]}
  discover.mockResolvedValueOnce(initial).mockResolvedValueOnce(changed)
  const {change} = mountEditor(cfg('agentpark'))
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openModels()
  await vi.waitFor(() => expect(start).toHaveBeenCalledExactlyOnceWith(30, [provider]))
  choose(1, beta)
  await vi.waitFor(() => expect(values()).toEqual(['agentpark',beta,'brief']))
  later.resolve(finished())
  await later.promise
  await nextTick()
  expect(discover).toHaveBeenCalledTimes(2)
  expect(values()).toEqual(['agentpark',beta,'brief'])
  expect(change).toHaveBeenCalledTimes(1)
})

test('a removed implicit model stays visible until a valid replacement is chosen', async () => {
  const replacement = {fields:[field('model',astra,astra)]}
  discover.mockResolvedValueOnce(initial).mockResolvedValue(replacement)
  const {value, change, ready} = mountEditor(cfg('agentpark'))
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openModels()
  await vi.waitFor(() => expect(ready).toHaveBeenLastCalledWith(false))
  expect(start).toHaveBeenCalledExactlyOnceWith(30, [provider])
  expect(selects()[1].selectedOptions[0].disabled).toBe(true)
  expect(values()).toEqual(['agentpark',alpha,'medium'])
  expect(change).not.toHaveBeenCalled()
  choose(1, astra)
  await vi.waitFor(() => expect(value.value).toEqual(cfg('agentpark',{model:astra})))
  expect(ready).toHaveBeenLastCalledWith(true)
})

test('a late model refresh cannot replace newer selections and their available options', async () => {
  const later = deferred<typeof refreshed>()
  const changed = {fields:[field('model',beta,alpha,beta), field('style','brief','brief','long')]}
  discover.mockResolvedValueOnce(initial).mockReturnValueOnce(later.promise).mockResolvedValueOnce(changed)
  const {change} = mountEditor(cfg('agentpark'))
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openModels()
  await vi.waitFor(() => expect(discover).toHaveBeenCalledTimes(2))
  expect(start).toHaveBeenCalledExactlyOnceWith(30, [provider])
  choose(1, beta)
  await vi.waitFor(() => expect(values()).toEqual(['agentpark',beta,'brief']))
  later.resolve(refreshed)
  await later.promise
  await nextTick()
  expect(offered()).toEqual([alpha,beta])
  expect(values()).toEqual(['agentpark',beta,'brief'])
  expect(change).toHaveBeenCalledTimes(1)
})

test('the selected provider updates first, then remaining chat providers use their exact decoded IDs', async () => {
  const encoded = 'A%2FB%21/vendor/model'
  const other = 'A/B!'
  const first = {fields:[field('model', alpha, encoded, alpha, 'A%2FB%21/other', beta)]}
  const updated = {fields:[field('model', alpha, encoded, alpha, beta, astra)]}
  const pending = deferred<ProviderLimitTestResponse>()
  start.mockResolvedValueOnce(finished()).mockReturnValueOnce(pending.promise)
  discover.mockResolvedValueOnce(first).mockResolvedValue(updated)
  const {change} = mountEditor(cfg('agentpark'))
  await vi.waitFor(() => expect(values()).toHaveLength(2))
  openModels()
  await vi.waitFor(() => expect(offered()).toContain(astra))
  expect(start.mock.calls).toEqual([[30,[provider]], [30,[other]]])
  expect(scanning()).toBe(true)
  const failed = finished('unreachable')
  failed.result.providers = {[other]:{...failed.result.providers[provider]!, provider_id:other}}
  pending.resolve(failed)
  await vi.waitFor(() => expect(scanning()).toBe(false))
  expect(document.querySelector('[role=alert]')?.textContent).toContain(other)
  expect(offered()).toContain(astra)
  expect(change).not.toHaveBeenCalled()
})

test('an unbound menu refreshes only listed providers and publishes new models before a slow peer finishes', async () => {
  const first = {fields:[field('model','unbound','unbound',alpha,beta,'peer/other')]}
  const updated = {fields:[field('model','unbound','unbound',alpha,beta,astra,'peer/other')]}
  const progress = finished()
  progress.job = {...progress.job, status:'running', index:2, provider_id:'peer'}
  progress.result.model_refresh_status = 'running'
  progress.result.model_refresh_completed_providers = 1
  const pending = deferred<ProviderLimitTestResponse>()
  start.mockResolvedValueOnce(progress)
  poll.mockReturnValueOnce(pending.promise)
  discover.mockResolvedValueOnce(first).mockResolvedValue(updated)
  const {change} = mountEditor(cfg('agentpark'))
  await vi.waitFor(() => expect(values()).toHaveLength(2))
  openModels()
  await vi.waitFor(() => expect(offered()).toContain(astra))
  expect(start).toHaveBeenCalledExactlyOnceWith(30, [provider,'peer'])
  expect(scanning()).toBe(true)
  expect(values()).toEqual(['agentpark','unbound'])
  const complete = finished()
  complete.result.providers.peer = {...complete.result.providers[provider]!, provider_id:'peer'}
  pending.resolve(complete)
  await vi.waitFor(() => expect(scanning()).toBe(false), {timeout:2500})
  expect(change).not.toHaveBeenCalled()
})

test('external ACP models do not invoke the AgentPark provider catalog', async () => {
  vi.mocked(listAcpTargets).mockResolvedValue({targets:[{...nativeTarget, value:'external'}]})
  discover.mockResolvedValueOnce(initial)
  mountEditor(cfg('external'))
  await vi.waitFor(() => expect(values()).toHaveLength(3))
  openModels()
  await nextTick()
  expect(start).not.toHaveBeenCalled()
  expect(discover).toHaveBeenCalledTimes(1)
})

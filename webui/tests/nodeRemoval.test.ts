import { expect, it, vi } from 'vitest'
import { useNodeRemoval } from '../src/composables/useNodeRemoval'

function subject() {
  const target = { id: 'node-a', name: '财务', graphId: 'graph-a' }
  const remove = vi.fn(async (_id: string, _graphId: string) => {})
  return { target, remove, actions: useNodeRemoval({ target: () => target, remove }) }
}

it('cancels deletion without calling the server', async () => {
  const { actions, remove } = subject()
  actions.request()
  expect(actions.pending.value?.name).toBe('财务')
  actions.cancel()
  await actions.confirm()
  expect(remove).not.toHaveBeenCalled()
})

it.each(['id', 'graphId'] as const)('does not delete after the %s selection changes', async field => {
  const { actions, target, remove } = subject()
  actions.request()
  target[field] = 'other'
  await actions.confirm()
  expect(remove).not.toHaveBeenCalled()
  expect(actions.pending.value).toBeNull()
})

it('prevents duplicate requests, displays failures and allows a deliberate retry', async () => {
  const { actions, remove } = subject()
  let reject!: (error: Error) => void
  remove.mockImplementationOnce(() => new Promise((_resolve, fail) => { reject = fail }))
  actions.request()
  const pending = actions.confirm()
  await actions.confirm()
  expect(remove).toHaveBeenCalledExactlyOnceWith('node-a', 'graph-a')
  reject(new Error('node is busy'))
  await pending
  expect(actions.error.value).toBe('node is busy')
  expect(actions.busy.value).toBe(false)
  expect(actions.pending.value).not.toBeNull()
  await actions.confirm()
  expect(actions.error.value).toBe('')
  expect(actions.pending.value).toBeNull()
})

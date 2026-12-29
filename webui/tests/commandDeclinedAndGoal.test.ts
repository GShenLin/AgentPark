import { createSSRApp, effectScope, h, ref } from 'vue'
import { renderToString } from '@vue/server-renderer'
import { afterEach, describe, expect, it, vi } from 'vitest'
import ResponseCommandExecution from '../src/components/ResponseCommandExecution.vue'
import PersistentGoalBanner from '../src/components/PersistentGoalBanner.vue'
import { classifyCommandOutcome } from '../src/components/memoryDetailLabels'
import { useNodeGoal } from '../src/components/agent-board/useNodeGoal'
import type { AgentBoardContext } from '../src/components/agent-board/context'
import { setLocale } from '../src/i18n'

afterEach(() => setLocale('en-US'))

describe('declined command vs nonzero exit classification and rendering', () => {
  it('uses the command status when there are no output rows', async () => {
    const html = await renderToString(createSSRApp({
      render: () => h(ResponseCommandExecution, {
        command: { command: 'echo ok', status: 'completed', returncode: 0, outputs: [] },
      }),
    }))
    expect(html).toContain('data-command-outcome="succeeded"')
  })

  it('classifies user-declined, policy-declined, nonzero exit, and succeeded commands distinctly', () => {
    expect(classifyCommandOutcome({ status: 'declined', reason: 'User rejected command', returncode: 1 })).toEqual({
      kind: 'declined',
      declinedByPolicy: false,
      exitCode: null,
      reason: 'User rejected command',
      status: 'declined',
    })
    expect(classifyCommandOutcome({ status: 'permission_denied', reason: 'Blocked by domain policy' })).toEqual({
      kind: 'declined',
      declinedByPolicy: true,
      exitCode: null,
      reason: 'Blocked by domain policy',
      status: 'permission_denied',
    })
    expect(classifyCommandOutcome({ status: 'failed', returncode: 2 })).toEqual({
      kind: 'failed',
      declinedByPolicy: false,
      exitCode: 2,
      reason: '',
      status: 'failed',
    })
    expect(classifyCommandOutcome({ status: 'completed', returncode: 0 })).toEqual({
      kind: 'succeeded',
      declinedByPolicy: false,
      exitCode: 0,
      reason: '',
      status: 'completed',
    })
  })

  it.each([
    { locale: 'en-US' as const, declinedLabel: 'Declined', policyLabel: 'Policy declined', failedLabel: 'Failed (exit 2)' },
    { locale: 'zh-CN' as const, declinedLabel: '已拒绝', policyLabel: '策略拦截', failedLabel: '失败（退出码 2）' },
  ])('renders declined commands separately from nonzero-exit failures in $locale', async ({ locale, declinedLabel, policyLabel, failedLabel }) => {
    setLocale(locale)

    const userDeclinedHtml = await renderToString(createSSRApp({
      render: () => h(ResponseCommandExecution, {
        command: {
          command: 'rm -rf /tmp/demo',
          status: 'declined',
          reason: 'Rejected by operator',
          outputs: [],
        },
      }),
    }))
    expect(userDeclinedHtml).toContain('data-command-outcome="declined"')
    expect(userDeclinedHtml).toContain('outcome-declined')
    expect(userDeclinedHtml).toContain(declinedLabel)
    expect(userDeclinedHtml).toContain('Rejected by operator')
    expect(userDeclinedHtml).not.toContain(failedLabel)

    const policyDeclinedHtml = await renderToString(createSSRApp({
      render: () => h(ResponseCommandExecution, {
        command: {
          command: 'curl http://169.254.169.254/latest',
          outputs: [{ status: 'permission_denied', reason: 'Private IP blocked' }],
        },
      }),
    }))
    expect(policyDeclinedHtml).toContain('data-command-outcome="declined"')
    expect(policyDeclinedHtml).toContain(policyLabel)
    expect(policyDeclinedHtml).toContain('Private IP blocked')

    const nonzeroExitHtml = await renderToString(createSSRApp({
      render: () => h(ResponseCommandExecution, {
        command: {
          command: 'pytest tests/',
          outputs: [{ status: 'failed', returncode: 2, stderr: 'AssertionError' }],
        },
      }),
    }))
    expect(nonzeroExitHtml).toContain('data-command-outcome="failed"')
    expect(nonzeroExitHtml).toContain('outcome-failed')
    expect(nonzeroExitHtml).toContain(failedLabel)
    expect(nonzeroExitHtml).not.toContain('outcome-declined')
  })
})

describe('useNodeGoal and PersistentGoalBanner', () => {
  it('exposes persisted goal summary metadata and stops the active goal cleanly', async () => {
    const clearNodeFields = vi.fn().mockResolvedValue(undefined)
    const setNodeFields = vi.fn().mockResolvedValue(undefined)
    const ctx = {
      nodes: ref([{ id: 'node-1', typeId: 'agent_node' }]),
      nodeConfigs: ref({
        'node-1': {
          goal: 'Ship release checklist without regressions',
          goal_state: { status: 'active', turn_count: 3, reason: 'In progress' },
        },
      }),
      clearNodeFields,
      setNodeFields,
    } as unknown as AgentBoardContext

    const scope = effectScope()
    const selectedId = ref<string | null>(null)
    const goal = scope.run(() => useNodeGoal(ctx, () => selectedId.value))!
    expect(goal.goalActive.value).toBe(false)
    await goal.stopGoal()
    expect(clearNodeFields).not.toHaveBeenCalled()
    selectedId.value = 'node-1'
    expect(goal.goalActive.value).toBe(true)
    expect(goal.goalText.value).toBe('Ship release checklist without regressions')
    expect(goal.goalStatus.value).toBe('active')
    expect(goal.goalTurnCount.value).toBe(3)
    expect(goal.goalReason.value).toBe('In progress')
    expect(goal.hasPersistedGoal.value).toBe(true)

    await goal.stopGoal()
    expect(clearNodeFields).toHaveBeenCalledWith('node-1', ['goal', 'goal_state'])
    scope.stop()
  })

  it.each([
    { locale: 'en-US' as const, status: 'Active', turn: 'Turn 4', stop: 'Stop goal' },
    { locale: 'zh-CN' as const, status: '进行中', turn: '第 4 轮', stop: '停止目标' },
  ])('renders a single-row persistent goal banner in $locale', async ({ locale, status, turn, stop }) => {
    setLocale(locale)
    const html = await renderToString(createSSRApp({
      render: () => h(PersistentGoalBanner, {
        active: true,
        goalText: 'Verify all deployment checks',
        status: 'active',
        turnCount: 4,
        hasPersistedGoal: true,
      }),
    }))
    expect(html).toContain('persistent-goal-banner')
    expect(html).toContain('data-goal-status="active"')
    expect(html).toContain(status)
    expect(html).toContain('Verify all deployment checks')
    expect(html).toContain(turn)
    expect(html).toContain(stop)
  })

  it('hides the banner when goal mode is inactive', async () => {
    const html = await renderToString(createSSRApp({
      render: () => h(PersistentGoalBanner, {
        active: false,
        goalText: '',
        status: '',
      }),
    }))
    expect(html).not.toContain('persistent-goal-banner')
  })
})

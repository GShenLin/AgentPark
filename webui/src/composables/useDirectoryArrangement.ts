import { ref, watch } from 'vue'
import { t } from '../i18n'

export type DirectoryOrder = 'nodes' | 'shortcuts' | 'projects'
export type DirectorySide = 'before' | 'after'

type Arrangement = Record<DirectoryOrder, string[]>

function emptyArrangement(): Arrangement {
  return { nodes: [], shortcuts: [], projects: [] }
}

function isStringList(value: unknown): value is string[] {
  return Array.isArray(value) && value.every(item => typeof item === 'string')
}

function readArrangement(raw: string | null): Arrangement {
  if (raw === null) return emptyArrangement()
  const saved: Partial<Arrangement> | null = JSON.parse(raw)
  if (saved && isStringList(saved.nodes) && isStringList(saved.shortcuts) && isStringList(saved.projects)) {
    return { nodes: saved.nodes, shortcuts: saved.shortcuts, projects: saved.projects }
  }
  throw new Error('Invalid workspace directory arrangement')
}

export function orderDirectoryItems<T>(items: readonly T[], order: readonly string[], key: (item: T) => string): T[] {
  const ranks = new Map(order.map((id, index) => [id, index]))
  return [...items].sort((left, right) => (ranks.get(key(left)) ?? order.length) - (ranks.get(key(right)) ?? order.length))
}

export function moveDirectoryItem(order: readonly string[], from: string, target: string, side: DirectorySide) {
  if (from === target || !order.includes(from) || !order.includes(target)) return [...order]
  const next = order.filter(id => id !== from)
  next.splice(next.indexOf(target) + Number(side === 'after'), 0, from)
  return next
}

export function useDirectoryArrangement(scope: () => string) {
  const arrangement = ref<Arrangement>(emptyArrangement())
  const error = ref('')
  const storageKey = () => `agentpark.directory.v1:${scope()}`

  watch(scope, () => {
    try {
      arrangement.value = readArrangement(window.localStorage.getItem(storageKey()))
      error.value = ''
    } catch {
      arrangement.value = emptyArrangement()
      error.value = t('workspace.directoryReadFailed')
    }
  }, { immediate: true })

  function save(next: Arrangement) {
    arrangement.value = next
    try {
      window.localStorage.setItem(storageKey(), JSON.stringify(next))
      error.value = ''
    } catch {
      error.value = t('workspace.directorySaveFailed')
    }
  }

  function move(kind: DirectoryOrder, shownIds: string[], from: string, target: string, side: DirectorySide) {
    const saved = arrangement.value[kind]
    const order = [...saved, ...shownIds.filter(id => !saved.includes(id))]
    save({ ...arrangement.value, [kind]: moveDirectoryItem(order, from, target, side) })
  }

  return { arrangement, error, move }
}

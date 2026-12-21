<script setup lang="ts">
import { computed, inject, onMounted, ref, watch } from 'vue'
import { AgentBoardKey } from './agent-board/context'
import { t } from '../i18n'
import { groupedNodes } from '../groups/groupedNodes'

const injected = inject(AgentBoardKey)
if (!injected) throw new Error('AgentBoard context not found')
const board = injected
const errors = ref<Record<string, string>>({})
const loading = ref<Set<string>>(new Set())
const query = ref('')
const items = computed(() => board.nodes.value.map(node => ({
  id: node.id,
  name: node.name,
  skills: [...new Set(board.nodeConfigs.value[node.id]?.skills ?? [])],
})).filter(node => {
  const search = query.value.trim().toLocaleLowerCase()
  const departmentNames = board.groups.groups.value
    .filter(group => group.members.some(member => member.node_id === node.id))
    .map(group => group.name)
  return !search || [node.name, ...departmentNames, ...node.skills].some(value => value.toLocaleLowerCase().includes(search))
}))
const sections = computed(() => groupedNodes(items.value, board.groups.groups.value).filter(section => section.nodes.length))

async function refreshSkills(ids: string[], isCurrent: () => boolean) {
  for (const id of ids) {
    loading.value.add(id)
    delete errors.value[id]
  }
  const results = await Promise.allSettled(ids.map(id => board.refreshNodeConfig(id)))
  if (!isCurrent()) return
  results.forEach((result, index) => {
    const id = ids[index]!
    if (result.status === 'rejected') errors.value[id] = String(result.reason?.message || result.reason)
    loading.value.delete(id)
  })
}

// Editor configs own the explicit skill selections. Reuse the board's versioned
// refresh/merge path so runtime updates and edits share the same source of truth.
onMounted(() => {
  watch(() => [board.currentGraphId.value, ...board.nodes.value.map(node => node.id)], (_value, _old, onCleanup) => {
    let current = true
    onCleanup(() => { current = false })
    errors.value = {}
    loading.value = new Set()
    void refreshSkills(board.nodes.value.map(node => node.id), () => current)
  }, { immediate: true })
})

function retry(id: string) {
  const graphId = board.currentGraphId.value
  void refreshSkills([id], () => graphId === board.currentGraphId.value)
}
</script>

<template>
  <nav class="agent-directory" :aria-label="t('memory.agentDirectory')">
    <header>
      <h2>{{ t('memory.agentDirectory') }}</h2>
      <p>{{ t('memory.agentDirectoryHint') }}</p>
      <input v-model="query" type="search" :placeholder="t('memory.searchAgents')" :aria-label="t('memory.searchAgents')" />
    </header>
    <div class="agent-directory-list">
      <p v-if="!board.nodes.value.length" class="directory-hint">{{ t('memory.noAgents') }}</p>
      <details v-for="section in sections" :key="section.id" class="directory-department" open>
        <summary>{{ section.group?.name || t('memory.ungroupedAgents') }} <span>{{ section.nodes.length }}</span></summary>
      <div v-for="node in section.nodes" :key="node.id" class="directory-entry">
        <button type="button" class="directory-agent" :aria-current="board.selectedNodeId.value === node.id ? 'true' : undefined" @click="board.selectNode(node.id)">
          <span class="directory-name">{{ node.name }}</span>
          <span v-if="section.group?.leader_id === node.id" class="directory-leader">{{ t('memory.departmentLeader') }}</span>
          <span v-if="loading.has(node.id)" class="directory-hint">{{ t('common.loading') }}</span>
          <span v-else-if="errors[node.id]" class="directory-hint">{{ t('memory.skillsLoadError') }}</span>
          <span v-else-if="node.skills.length" class="directory-skills" :aria-label="t('memory.configuredSkills')">
            <span v-for="skill in node.skills" :key="skill" class="directory-skill" :title="skill">{{ skill }}</span>
          </span>
          <span v-else class="directory-hint">{{ t('memory.noConfiguredSkills') }}</span>
        </button>
        <div v-if="errors[node.id]" class="directory-error" role="alert">
          <span>{{ errors[node.id] }}</span>
          <button type="button" @click="retry(node.id)">{{ t('nodeUi.retry') }}</button>
        </div>
      </div>
      </details>
    </div>
  </nav>
</template>

<style scoped>
.agent-directory { display: flex; flex-direction: column; width: 220px; flex: 0 0 220px; min-height: 0; background: var(--bg-secondary, #f7f9fd); border-right: 1px solid var(--border-color, #e2e9f2); }
header { padding: 20px 14px 12px; }
h2 { margin: 0; font-size: 14px; color: var(--text-primary); }
header p, .directory-hint { font-size: 11px; color: var(--text-secondary); line-height: 1.5; }
input { box-sizing: border-box; width: 100%; min-width: 0; padding: 7px 9px; border: 1px solid var(--border-color); border-radius: 8px; color: var(--text-primary); background: var(--bg-primary); }
.agent-directory-list { flex: 1; min-height: 0; overflow-y: auto; padding: 0 8px 12px; }
.directory-entry { margin-bottom: 6px; }
.directory-department summary { display: flex; justify-content: space-between; padding: 12px 6px; font-size: 12px; font-weight: 700; cursor: pointer; color: var(--text-primary); }
.directory-leader { font-size: 10px; color: var(--text-accent); }
.directory-agent { width: 100%; display: flex; flex-direction: column; gap: 8px; text-align: left; padding: 12px 10px; border: 1px solid transparent; border-radius: 10px; background: transparent; color: var(--text-primary); cursor: pointer; }
.directory-agent:hover { background: var(--bg-primary); }
.directory-agent[aria-current='true'] { background: var(--bg-primary); border-color: var(--text-accent, #4269c7); }
.directory-name { font-size: 13px; font-weight: 600; overflow-wrap: anywhere; }
.directory-skills { display: flex; flex-wrap: wrap; gap: 4px; }
.directory-skill { border-radius: 5px; padding: 3px 6px; background: var(--bg-tertiary, #edf2ff); color: var(--text-secondary); font-size: 10px; overflow-wrap: anywhere; }
.directory-error { padding: 0 10px 10px; font-size: 11px; color: var(--text-error, #ad3333); overflow-wrap: anywhere; }
@media (max-width: 720px) { .agent-directory { width: 150px; flex-basis: 150px; } header { padding: 12px 8px; } }
@media (max-width: 480px) { .agent-directory { width: 115px; flex-basis: 115px; } .directory-agent { padding: 8px 5px; } }
</style>

<script setup lang="ts">
import { t } from '../i18n'
import WorkspaceDirectoryIcon from '../components/WorkspaceDirectoryIcon.vue'

const current = defineModel<'projects' | 'discover' | 'personal'>({ required: true })
const tabs = [
  { id: 'projects', label: 'workspace.projectManagement' },
  { id: 'discover', label: 'mobile.discover' },
  { id: 'personal', label: 'personal.title' },
] as const
</script>

<template>
  <nav class="mobile-tabs" :aria-label="t('mobile.navigation')">
    <button v-for="tab in tabs" :key="tab.id" type="button" :aria-current="tab.id === current ? 'page' : undefined"
      @click="current = tab.id">
      <WorkspaceDirectoryIcon v-if="tab.id === 'projects'" kind="project" />
      <svg v-else viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round" aria-hidden="true">
        <path v-if="tab.id === 'discover'" d="M8 1.5a6.5 6.5 0 1 1 0 13 6.5 6.5 0 0 1 0-13Zm2.6 4L9 9l-3.6 1.6L7 7Z" />
        <template v-else><circle cx="8" cy="5" r="2.5" /><path d="M2.5 14v-1.2c0-2 2.5-3.3 5.5-3.3s5.5 1.3 5.5 3.3V14" /></template>
      </svg>
      <span>{{ t(tab.label) }}</span>
    </button>
  </nav>
</template>

<style scoped>
.mobile-tabs {
  flex: none; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 4px;
  padding: 4px max(10px, env(safe-area-inset-right)) max(4px, env(safe-area-inset-bottom)) max(10px, env(safe-area-inset-left));
  border-top: 1px solid var(--border-subtle); background: var(--bg-primary);
}
button {
  display: grid; justify-items: center; align-content: center; gap: 3px; min-height: 48px; padding: 4px;
  border: 0; border-radius: 8px; background: transparent; color: var(--text-secondary); font-size: 12px;
  -webkit-tap-highlight-color: transparent;
}
button:hover { background: transparent; color: var(--text-primary); box-shadow: none; transform: none; }
button[aria-current="page"] { color: var(--text-accent); font-weight: 650; }
button:focus:not(:focus-visible) { outline: none; }
button:focus-visible { outline-offset: -2px; }
svg { width: 20px; height: 20px; }
</style>

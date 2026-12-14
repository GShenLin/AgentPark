<script setup lang="ts">
import { computed } from 'vue'
import type { GraphInfo } from '../api'
import robot from '../assets/workspace-robot.png?no-inline'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'

const props = defineProps<{
  canManage: boolean
  currentProjectId: string | null
  projects: GraphInfo[]
  nodes: Record<string, { id: string; name: string }[]>
  nodeDirectoryError: string
}>()
const emit = defineEmits<{ newProject: []; openProject: [id: string]; openNode: [graphId: string, nodeId: string] }>()

const currentProject = computed(() => props.projects.find(project => project.id === props.currentProjectId))
const orderedProjects = computed(() => [
  ...props.projects.filter(project => project.id === props.currentProjectId),
  ...props.projects.filter(project => project.id !== props.currentProjectId),
])
const visibleProjects = computed(() => orderedProjects.value.slice(0, 6))
const allAgents = computed(() => orderedProjects.value.flatMap(project =>
  (props.nodes[project.id] ?? []).map(node => ({ ...node, graphId: project.id, projectName: project.name || project.id }))))
const visibleAgents = computed(() => allAgents.value.slice(0, 3))
</script>

<template>
  <main class="workspace-home">
    <div class="home-layout">
      <section class="home-hero">
        <div class="hero-content">
          <h1>AgentPark</h1>
          <h2>{{ t('workspace.homeTitle') }}</h2>
          <ul class="hero-capabilities">
            <li>{{ t('workspace.homeCapabilities.configureAI') }}</li>
            <li>{{ t('workspace.homeCapabilities.modelAgentCollaboration') }}</li>
            <li>{{ t('workspace.homeCapabilities.workflowsAndDevices') }}</li>
          </ul>
          <p class="hero-tagline">{{ t('workspace.homeTagline') }}</p>
        </div>
        <div class="hero-art" aria-hidden="true">
          <img :src="robot" class="hero-robot" alt="" width="1167" height="1347" fetchpriority="high" />
        </div>
      </section>

      <div class="home-content">
        <section class="home-projects">
          <header>
            <h2>{{ t('workspace.homeProjects') }}</h2>
            <ActionButton v-if="canManage && projects.length" compact @click="$emit('newProject')">{{ t('nodeUi.newGraph') }}</ActionButton>
          </header>
          <div v-if="visibleProjects.length" class="home-project-grid">
            <button v-for="project in visibleProjects" :key="project.id" type="button" class="home-project"
              :class="{ 'current-project': project.id === currentProject?.id }" @click="$emit('openProject', project.id)">
              <svg class="project-symbol" viewBox="0 0 20 20" width="24" height="24" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
                <path d="M2.5 6a1.5 1.5 0 0 1 1.5-1.5h4.1l1.5 2H16a1.5 1.5 0 0 1 1.5 1.5v6a1.5 1.5 0 0 1-1.5 1.5H4A1.5 1.5 0 0 1 2.5 14z" />
              </svg>
              <span class="project-details">
                <strong>{{ project.name || project.id }}</strong>
                <small v-if="nodes[project.id]">{{ t('workspace.homeNodeCount', { count: nodes[project.id]?.length ?? 0 }) }}</small>
              </span>
              <span class="home-arrow" aria-hidden="true">›</span>
            </button>
          </div>
          <p v-else class="home-empty">{{ t('workspace.homeNoProjects') }}</p>
          <p v-if="nodeDirectoryError" class="home-directory-error" role="status">{{ nodeDirectoryError }}</p>
        </section>

        <section v-if="currentProject" class="home-nodes">
          <header>
            <div><h2>{{ t('workspace.homeProjectNodes') }}</h2><p>{{ t('workspace.homeNodeCount', { count: allAgents.length }) }}</p></div>
          </header>
          <ul v-if="visibleAgents.length">
            <li v-for="node in visibleAgents" :key="JSON.stringify([node.graphId, node.id])">
              <button type="button" class="home-node" @click="emit('openNode', node.graphId, node.id)">
                <span class="node-symbol" aria-hidden="true"></span>
                <span class="agent-details"><strong>{{ node.name }}</strong><small>{{ node.projectName }}</small></span>
                <span class="home-arrow" aria-hidden="true">›</span>
              </button>
            </li>
          </ul>
          <p v-else class="home-empty">{{ t('workspace.homeNoAgents') }}</p>
        </section>
      </div>
    </div>
  </main>
</template>

<style scoped>
.workspace-home {
  --home-line: color-mix(in srgb, var(--text-primary) 13%, transparent);
  --home-accent: color-mix(in srgb, var(--text-accent) 60%, #458cba);
  --home-glow: color-mix(in srgb, #38aeda 25%, transparent);
  flex: 1; min-height: 0; overflow: auto; container-type: inline-size;
  background:
    radial-gradient(ellipse at 90% 10%, color-mix(in srgb, #38aeda 9%, transparent), transparent 58%),
    color-mix(in srgb, var(--bg-secondary) 68%, var(--bg-primary));
}
.home-layout {
  box-sizing: border-box; min-height: 100%; display: grid;
  grid-template-rows: auto auto;
  gap: clamp(12px, 2cqw, 24px); padding: clamp(12px, 2.4cqw, 40px);
}
.home-hero {
  position: relative; overflow: hidden; isolation: isolate;
  display: grid; grid-template-columns: minmax(0, 1fr) minmax(285px, 1fr); align-items: center;
  min-height: clamp(320px, 42dvh, 510px); padding: clamp(24px, 4.5cqw, 78px);
  padding-block: clamp(16px, 3.5cqw, 54px); gap: clamp(4px, 2cqw, 30px);
  border: 1px solid var(--home-line); border-radius: clamp(17px, 2cqw, 30px);
  background: radial-gradient(ellipse at 80% 53%, var(--home-glow), transparent 60%), var(--bg-primary);
  box-shadow: 0 18px 42px -30px color-mix(in srgb, var(--text-primary) 44%, transparent);
}
.hero-content { position: relative; z-index: 1; min-width: 0; }
h1, h2, p { margin: 0; }
.hero-content h1 { font-size: clamp(44px, 7.2cqw, 108px); line-height: .95; letter-spacing: -.06em; }
.hero-content h2 { margin-top: clamp(26px, 3cqw, 40px); font-size: clamp(20px, 2.7cqw, 38px); font-weight: 650; line-height: 1.2; }
.hero-capabilities {
  display: grid; gap: clamp(7px, .8cqw, 11px);
  margin: clamp(22px, 2.4cqw, 30px) 0 0; padding-inline-start: 1.2em;
  color: var(--text-secondary); font-size: clamp(14px, 1.25cqw, 16px); line-height: 1.5;
}
.hero-capabilities li::marker { color: var(--home-accent); }
.hero-tagline {
  margin-top: clamp(20px, 2.4cqw, 30px); padding-inline-start: 12px;
  border-inline-start: 2px solid var(--home-accent);
  color: var(--text-primary); font-size: clamp(15px, 1.35cqw, 18px); font-weight: 600; line-height: 1.5; text-wrap: pretty;
}
.hero-art { position: relative; display: grid; place-items: center; min-width: 0; isolation: isolate; }
.hero-art::before {
  content: ''; position: absolute; z-index: -1; inset: -4% -10%;
  background: radial-gradient(circle, color-mix(in srgb, var(--home-accent) 32%, transparent) 1px, transparent 1.5px) 0 0 / 21px 21px;
  mask-image: radial-gradient(ellipse, #000 23%, transparent 74%);
}
.hero-art::after {
  content: ''; position: absolute; z-index: -1; width: 87%; aspect-ratio: 1;
  border: 1px solid var(--home-line); border-radius: 50%;
  box-shadow: 0 0 0 clamp(18px, 3cqw, 48px) color-mix(in srgb, var(--home-accent) 6%, transparent);
}
.hero-robot {
  display: block; width: 104%; max-width: 720px; height: clamp(340px, 54dvh, 650px);
  object-fit: contain; filter: drop-shadow(0 18px 26px #17344529);
}
.home-content { display: grid; grid-template-columns: minmax(0, 1.65fr) minmax(200px, 1fr); gap: clamp(12px, 2cqw, 24px); }
.home-content > section { min-width: 0; border: 1px solid var(--home-line); border-radius: 18px; background: var(--bg-primary); padding: clamp(14px, 2cqw, 28px); }
.home-content header { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 14px; }
.home-content h2 { font-size: clamp(16px, 1.65cqw, 21px); font-weight: 650; }
.home-content header p { margin-top: 4px; color: var(--text-secondary); font-size: 12px; overflow-wrap: anywhere; }
.home-project-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 175px), 1fr)); gap: 8px; }
.home-project, .home-node {
  display: flex; text-align: start; align-items: center; gap: 9px; width: 100%; min-width: 0;
  border-radius: 9px; border: 1px solid transparent; background: transparent; color: var(--text-primary); cursor: pointer;
}
.home-project { padding: 12px; border-color: var(--home-line); min-height: 74px; }
.home-project.current-project { background: color-mix(in srgb, var(--home-accent) 9%, var(--bg-primary)); }
.home-project:hover, .home-node:hover { background: var(--bg-hover); border-color: var(--home-line); }
.project-symbol { flex: none; color: var(--home-accent); }
.project-details { display: grid; flex: 1; min-width: 0; gap: 3px; }
.project-details strong, .home-node > span:nth-child(2) { text-overflow: ellipsis; overflow: hidden; white-space: nowrap; }
.project-details small, .home-empty { color: var(--text-secondary); font-size: 12px; }
.home-directory-error { color: var(--ui-danger-text); font-size: 12px; overflow-wrap: anywhere; white-space: pre-line; }
.home-arrow { margin-inline-start: auto; color: var(--text-secondary); font-size: 19px; }
.home-nodes ul { margin: 0; list-style: none; padding: 0; max-height: 248px; overflow: auto; }
.home-node { min-height: 34px; padding: 4px 7px; }
.agent-details { display: grid; min-width: 0; gap: 2px; }
.agent-details strong, .agent-details small { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.agent-details small { color: var(--text-secondary); font-size: 11px; }
.node-symbol { flex: none; width: 8px; height: 8px; border: 1.5px solid var(--home-accent); border-radius: 2px; }
@container (max-width: 650px) {
  .home-hero, .home-content { grid-template-columns: minmax(0, 1fr); }
  .home-hero { gap: 24px; padding: 24px; }
  .hero-robot { width: 100%; height: clamp(220px, 48cqw, 320px); }
  .hero-art::after { width: min(70%, 290px); }
}
</style>

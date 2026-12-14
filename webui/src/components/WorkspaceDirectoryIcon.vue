<script setup lang="ts">
import type { WorkspaceDirectoryFeatureId } from '../workspaceDirectoryFeatures'

defineProps<{ kind: WorkspaceDirectoryFeatureId | 'project' | 'settings' }>()
</script>

<template>
  <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path v-if="kind === 'skills'" d="M4.2 2.5h7.6a1 1 0 0 1 1 1V13H4.2a1.7 1.7 0 0 1 0-3.4h8.6M4.2 2.5a1.7 1.7 0 0 0-1.7 1.7v7.1m3-5.8h4.5" />
    <template v-else-if="kind === 'gateway'"><circle cx="5.4" cy="6" r="2.8" /><path d="m7.4 8 4.7 4.7 1.4-1.4m-3.3-.5 1.4-1.4" /></template>
    <path v-else-if="kind === 'billing'" d="M4 2h8v12l-2-1.3L8 14l-2-1.3L4 14zM6 5.5h4M6 8h4m-4 2.5h2" />
    <path v-else-if="kind === 'presets'" d="m8 2 1.8 3.7 4.1.6-3 2.9.7 4.1L8 11.4l-3.6 1.9.7-4.1-3-2.9 4.1-.6z" />
    <template v-else-if="kind === 'schedule'"><circle cx="8" cy="8" r="5.5" /><path d="M8 4.8v3.3l2.1 1.4" /></template>
    <template v-else-if="kind === 'settings'">
      <path d="m6.8 2-.4 1.7-1 .6-1.7-.5-1.2 2.1 1.2 1.2v1.8l-1.2 1.2 1.2 2.1 1.7-.5 1 .6.4 1.7h2.4l.4-1.7 1-.6 1.7.5 1.2-2.1-1.2-1.2V7.1l1.2-1.2-1.2-2.1-1.7.5-1-.6L9.2 2Z" />
      <circle cx="8" cy="8" r="2" />
    </template>
    <path v-else d="M2 5a1 1 0 0 1 1-1h3l1.4 1.5H13a1 1 0 0 1 1 1v4.8a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1z" />
  </svg>
</template>

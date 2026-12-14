<script setup lang="ts">
import type { GraphInfo } from '../api'
import { t } from '../i18n'
import ConversationHeader from './ConversationHeader.vue'
import ConversationWindow from './ConversationWindow.vue'
import KnowledgeScopeEditor from './KnowledgeScopeEditor.vue'

defineProps<{ project: GraphInfo }>()
const emit = defineEmits<{ close: [] }>()
</script>

<template>
  <ConversationWindow size="form" :label="t('workspace.projectKnowledge')" @close="emit('close')">
    <ConversationHeader :title="t('workspace.projectKnowledge')" :subtitle="project.name || project.id" @close="emit('close')" />
    <div class="project-knowledge-body">
      <KnowledgeScopeEditor :scope="{ graphId: project.id }" standalone />
    </div>
  </ConversationWindow>
</template>

<style scoped>
.project-knowledge-body { flex: 1; min-height: 0; overflow: auto; padding: 20px; }
</style>

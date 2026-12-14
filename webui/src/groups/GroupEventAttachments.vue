<script setup lang="ts">
import { attachmentPreviewHref, isImageAttachment, type MessageAttachment, type MessageResource } from '../composables/messageAttachments'
import { computed } from 'vue'
import FileOpenLink from '../components/FileOpenLink.vue'
const props = defineProps<{ resources: MessageResource[]; nodeId?: string; graphId?: string }>()
const context = computed(() => props.nodeId && props.graphId ? { nodeId: props.nodeId, graphId: props.graphId } : null)
const files = computed<MessageAttachment[]>(() => props.resources.map(resource => ({
  path: resource.uri, name: resource.name || resource.uri, kind: resource.kind, mime: resource.mime,
})))
</script>

<template>
  <div v-if="files.length" class="group-event-attachments">
    <FileOpenLink v-for="file in files" :key="file.path" :href="file.path" :context="context" target="_blank" rel="noreferrer">
      <img v-if="isImageAttachment(file)" :src="attachmentPreviewHref(file, context)" :alt="file.name" loading="lazy" />
      <span>{{ file.name }}</span>
    </FileOpenLink>
  </div>
</template>

<style scoped>
.group-event-attachments { display: flex; flex-wrap: wrap; gap: 8px; }
a { display: flex; flex-direction: column; gap: 4px; padding: 8px; max-width: 190px; border: 1px solid var(--border-light); border-radius: 10px; }
img { width: 96px; height: 80px; object-fit: contain; }
span { overflow-wrap: anywhere; }
</style>

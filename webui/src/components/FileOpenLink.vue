<script setup lang="ts">
import { inject } from 'vue'
import type { FileReadContext } from '../api'
import { fileHref } from '../fileHref'
import { memoryFileContextKey } from '../composables/useMemoryFilePreview'
import { useMarkdownInteractions } from '../composables/useMarkdownInteractions'
import MarkdownInteractionDialogs from './MarkdownInteractionDialogs.vue'

const props = defineProps<{ href: string; context?: FileReadContext | null; download?: boolean }>()
const inherited = inject(memoryFileContextKey, () => null)
const context = () => props.context === undefined ? inherited() : props.context
const interaction = useMarkdownInteractions({ context, openLinkedImageAsFile: true })
</script>

<template>
  <a :href="fileHref(href, context(), download)" :download="download ? '' : undefined" target="_blank" rel="noreferrer noopener" @click="interaction.handleClick">
    <slot />
    <MarkdownInteractionDialogs :interaction="interaction" />
  </a>
</template>

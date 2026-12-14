<script setup lang="ts">
import type { MarkdownInteractions } from '../composables/useMarkdownInteractions'
import MemoryFileDiffDialog from './MemoryFileDiffDialog.vue'
import ImageLightbox from './ImageLightbox.vue'

defineProps<{ interaction: MarkdownInteractions }>()
</script>

<template>
  <MemoryFileDiffDialog
    :open="interaction.diffPatches.value.length > 0"
    :path="interaction.diffPath.value"
    :patches="interaction.diffPatches.value"
    @close="interaction.closeDiff"
  />
  <ImageLightbox
    :open="!!interaction.previewImage.value.src"
    :src="interaction.previewImage.value.src"
    :alt="interaction.previewImage.value.alt"
    @close="interaction.previewImage.value = { src: '', alt: '' }"
  />
</template>

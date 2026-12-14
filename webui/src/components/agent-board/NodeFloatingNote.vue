<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{
  note?: string
  flow?: boolean
}>()

const text = computed(() => String(props.note || '').trim())
</script>

<template>
  <div v-if="text" class="node-floating-note" :class="{ 'in-flow': flow }" :title="text">{{ text }}</div>
</template>

<style scoped>
.node-floating-note {
  position: absolute;
  z-index: 4;
  left: 0;
  bottom: calc(100% + 8px);
  width: 100%;
  max-height: 112px;
  overflow: hidden;
  padding: 9px 11px;
  border: 1px solid color-mix(in srgb, var(--accent-amber) 30%, var(--border-light));
  border-radius: 9px;
  background: color-mix(in srgb, var(--accent-amber) 9%, var(--bg-primary));
  color: var(--text-primary);
  box-shadow: var(--shadow-md);
  font-size: 12px;
  line-height: 1.45;
  overflow-wrap: anywhere;
  white-space: pre-wrap;
  pointer-events: none;
  box-sizing: border-box;
}
.node-floating-note.in-flow {
  position: relative;
  bottom: auto;
  max-height: 240px;
  overflow-y: auto;
  pointer-events: auto;
  user-select: text;
}
</style>

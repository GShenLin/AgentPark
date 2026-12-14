<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { getActiveApiBase, requestApiJson } from '../api'
const props = defineProps<{ graphId: string; nodeId: string; turnId: string }>()
const text = ref(''), error = ref(''), loading = ref(true)
let disposed = false
onBeforeUnmount(() => { disposed = true })
onMounted(async () => {
  try {
    const result = await requestApiJson(getActiveApiBase(), `/api/graphs/${encodeURIComponent(props.graphId)}/nodes/${encodeURIComponent(props.nodeId)}/knowledge-deposit/turns/${encodeURIComponent(props.turnId)}`)
    if (!disposed) text.value = result.text
  } catch (e) { if (!disposed) error.value = e instanceof Error ? e.message : String(e) }
  finally { if (!disposed) loading.value = false }
})
</script>
<template><p v-if="loading">正在读取…</p><p v-else-if="error" role="alert">{{ error }}</p><pre v-else class="source-text">{{ text }}</pre></template>
<style scoped>.source-text { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 320px; overflow: auto; font: inherit; font-size: 13px; }</style>

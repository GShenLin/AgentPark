<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import ActionButton from './ActionButton.vue'
import { readApplicationSource, type ApplicationSource } from '../knowledgeDepositApi'
const props = defineProps<{ libraryId: string; entryId: string }>()
const emit = defineEmits<{ close: [] }>()
const source = ref<ApplicationSource | null>(null), error = ref(''), loading = ref(false)
let generation = 0
async function load() {
  const current = ++generation
  source.value = null; error.value = ''; loading.value = true
  try { const result = await readApplicationSource(props.libraryId, props.entryId); if (current === generation) source.value = result }
  catch (e) { if (current === generation) error.value = e instanceof Error ? e.message : String(e) }
  finally { if (current === generation) loading.value = false }
}
watch(() => [props.libraryId, props.entryId], load, { immediate: true })
onBeforeUnmount(() => { generation++ })
const liveLink = computed(() => {
  const target = source.value?.live_source
  if (!target) return ''
  const url = new URL(window.location.href)
  url.searchParams.set('graph', target.graph_id); url.searchParams.set('node', target.node_id)
  return url.href
})
</script>
<template>
  <Teleport to="body"><div class="knowledge-dialog-overlay source-overlay" @keydown.esc.stop="emit('close')">
    <section class="knowledge-dialog" role="dialog" aria-modal="true" aria-label="沉淀原文">
      <header><h2>{{ source?.title || '沉淀原文' }}</h2><ActionButton @click="emit('close')">关闭</ActionButton></header>
      <p v-if="loading">正在读取原文快照…</p><p v-if="error" role="alert">{{ error }}</p>
      <template v-if="source"><p>来源：{{ source.provenance.graph_id }} / {{ source.provenance.node_id }} · {{ source.created_at }}</p>
        <a v-if="liveLink" :href="liveLink" target="_blank" rel="noopener">打开来源智能体</a>
        <p v-else>来源聊天已清理、删除或不可用；此处保留沉淀时的原文快照。</p>
        <pre class="source-text">{{ source.body }}</pre>
      </template>
    </section>
  </div></Teleport>
</template>
<style scoped src="./knowledgeDialog.css"></style>

<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { computed, ref, watch } from 'vue'
import { getSkillDetail, type SkillEntry, type SkillDetail, type SkillSource } from '../../skillsApi'
import { useDialogLifecycle } from '../../composables/useDialogLifecycle'
import { renderSkillDocument } from './skillMarkdown'
import { localizedSkill, skillResourceDescriptionZh } from '../../i18n/skillCopy'
import ActionButton from '../ActionButton.vue'

const props = defineProps<{ entry: SkillEntry; sourceKind?: SkillSource['kind'] }>()
const emit = defineEmits<{ close: [] }>()
const dialog = ref<HTMLElement | null>(null)
const detail = ref<SkillDetail | null>(null)
const error = ref('')
const loading = ref(false)
const source = ref(false)
const display = computed(() => localizedSkill(props.sourceKind, props.entry.name, props.entry.description))
const html = computed(() => renderSkillDocument(display.value.instructions ?? detail.value?.content ?? ''))
const resourceTypes: Record<string, string> = { reference: '参考资料', script: '脚本', asset: '素材' }
const resources = computed(() => detail.value?.resources.map(resource => ({
  ...resource,
  description: source.value ? resource.summary : skillResourceDescriptionZh(props.sourceKind, props.entry.name, resource.path)
    ?? (display.value.instructions ? '' : resource.summary),
})) ?? [])
useDialogLifecycle(dialog, ref(true), () => emit('close'))
watch(() => [props.entry.root_id, props.entry.path] as const, async ([rootId, path], _, onCleanup) => {
  let stale = false
  onCleanup(() => { stale = true })
  detail.value = null; error.value = ''; loading.value = true
  try { const result = await getSkillDetail(rootId, path); if (!stale) detail.value = result }
  catch (e) { if (!stale) error.value = e instanceof Error ? e.message : String(e) }
  finally { if (!stale) loading.value = false }
}, { immediate: true })
</script>

<template>
  <div class="skill-overlay" @click.self="emit('close')">
    <section ref="dialog" class="skill-dialog skill-detail-dialog" role="dialog" aria-modal="true" aria-labelledby="skill-detail-title" tabindex="-1">
      <header class="skill-dialog-head"><div><small>{{ t('settingsContent.skills.detailTitle') }} <span v-if="entry.version">· {{ entry.version }}</span></small><h2 id="skill-detail-title">{{ display.title }}</h2></div><ActionButton compact @click="emit('close')">{{ t('common.close') }}</ActionButton></header>
      <div class="skill-detail-body">
        <p class="skill-description">{{ source ? entry.description : display.description }}</p>
        <p class="skill-path">{{ entry.path }}/SKILL.md</p>
        <p v-if="entry.shadowed_by" class="skill-notice">{{ t('settingsContent.skills.shadowed', { source: entry.shadowed_by }) }}</p>
        <p v-if="entry.error || detail?.error || error" class="skill-error" role="alert">{{ appErrorMessage(error || detail?.error || entry.error) }}</p>
        <details v-if="entry.used_by.length"><summary>{{ entry.used_by.length }} 处智能体或模板引用</summary><ul><li v-for="location in entry.used_by" :key="location" class="skill-path">{{ location }}</li></ul></details>
        <p v-if="loading" role="status">{{ t('settingsContent.skills.reading') }}</p>
        <template v-if="detail">
          <div v-if="detail.tools.length || detail.mcp_servers.length" class="skill-dependencies"><strong>{{ t('settingsContent.skills.dependencies') }}</strong><span v-for="tool in detail.tools" :key="tool" class="skill-badge">{{ tool }}</span><span v-for="server in detail.mcp_servers" :key="server" class="skill-badge">MCP · {{ server }}</span></div>
          <div class="skill-document-head"><h3>{{ source ? '原文' : display.instructions ? '中文使用说明' : '使用说明' }}</h3><ActionButton compact @click="source = !source">{{ source ? (display.instructions ? '返回中文说明' : '返回阅读模式') : '查看原文' }}</ActionButton></div>
          <pre v-if="source" class="skill-source">{{ detail.content }}</pre>
          <div v-else class="skill-markdown" v-html="html" />
          <details v-if="resources.length" class="skill-resources"><summary>{{ t('settingsContent.skills.bundled') }} {{ resources.length }} {{ t('settingsContent.skills.filesUnit') }}</summary><ul><li v-for="resource in resources" :key="resource.path"><strong>{{ resource.path }}</strong><small>{{ resourceTypes[resource.type] ?? t('settingsContent.knowledge.filesUnit') }} · {{ resource.size_bytes.toLocaleString() }} {{ t('settingsContent.skills.bytesUnit') }}</small><p v-if="resource.description">{{ resource.description }}</p></li></ul></details>
        </template>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { onMounted } from 'vue'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import { useConversationImport } from '../composables/useConversationImport'

const props = defineProps<{ graphId: string; nodeId: string }>()
const emit = defineEmits<{ close: [] }>()
const { source, sourceGraph, query, sources, graphs, selectedSource, isFile, filtered, selected,
  preview, result, imported, resumedSession, busy, loading, error, messageCount, original, originalNext,
  originalId, initialize, load, fileChanged, toggle, prepare, save, readOriginal, resumeImported, revise, refreshSources } = useConversationImport(props)
onMounted(initialize)
function upload(event: Event) { void fileChanged((event.target as HTMLInputElement).files?.[0]) }
</script>

<template>
  <Teleport to="body">
    <div class="conversation-import-overlay" @keydown.esc.stop="!busy && emit('close')">
      <section class="conversation-import-dialog" role="dialog" aria-modal="true" :aria-label="t('import.title')" tabindex="-1">
        <header><h2>{{ t('import.title') }}</h2><ActionButton :disabled="busy" @click="emit('close')">{{ t('import.close') }}</ActionButton></header>
        <p class="target">{{ t('import.target', { graph: graphId, node: nodeId }) }}</p>
        <p>{{ t('import.hint') }}</p>
        <p v-if="error" role="alert">{{ error }}</p>
        <fieldset :disabled="busy || loading || !!preview">
          <label>{{ t('import.source') }}
            <select v-model="source"><option v-for="item in sources" :key="item.id" :value="item.id">{{ t(`import.source.${item.id}`) }}</option></select>
          </label>
          <label v-if="source === 'agentpark'">{{ t('import.graph') }}
            <select v-model="sourceGraph"><option v-for="graph in graphs" :key="graph.id" :value="graph.id">{{ graph.name }}</option></select>
          </label>
          <label v-if="isFile">{{ t('import.file') }}<input :key="source" type="file" accept=".json,application/json" @change="upload" /></label>
        </fieldset>
        <p v-if="selectedSource && !selectedSource.available" class="notice" role="status">
          {{ ['chatgpt', 'doubaowork'].includes(source) ? t(`import.${source}Connection`) : selectedSource.mode === 'desktop' ? t('import.desktopUnavailable') : t('import.localUnavailable') }}
        </p>
        <template v-if="['chatgpt', 'doubaowork'].includes(source) && !selectedSource?.available">
          <p v-if="selectedSource?.detail" role="alert">{{ selectedSource.detail }}</p>
          <p>{{ t(`import.${source}Launcher`) }}</p>
          <p>{{ t(`import.${source}Access`) }}</p>
          <ActionButton :disabled="busy || loading" @click="refreshSources">{{ t('import.refreshConnection') }}</ActionButton>
        </template>
        <template v-if="selectedSource?.available">
          <p v-if="source === 'codex_local'">{{ t('import.codexScope') }}</p>
          <p v-if="source === 'claude_code'">{{ t('import.claudeCodeScope') }}</p>
          <p v-if="source === 'doubaowork'">{{ t('import.doubaoworkScope') }}</p>
          <div class="toolbar">
            <input v-model="query" type="search" :placeholder="t('import.search')" :aria-label="t('import.search')" />
            <ActionButton v-if="!isFile" :disabled="busy || loading || !!preview" @click="load">{{ t('import.refresh') }}</ActionButton>
            <span>{{ t('import.selected', { count: selected.length }) }}</span>
          </div>
          <p v-if="loading" role="status">{{ t('import.loading') }}</p>
          <div v-else-if="filtered.length" class="conversation-list">
            <label v-for="item in filtered" :key="item.id" class="conversation-row">
              <input type="checkbox" :checked="selected.includes(item.id)" :disabled="!item.available || busy || !!preview" @change="toggle(item.id)" />
              <span>{{ item.title }}<small v-if="!item.available">{{ item.reason }}</small></span>
            </label>
          </div>
          <p v-else>{{ t('import.empty') }}</p>
          <ActionButton v-if="!preview" variant="primary" :disabled="busy || loading || !selected.length" @click="prepare">{{ busy ? t('import.loading') : t('import.preview') }}</ActionButton>
        </template>

        <section v-if="preview" class="preview">
          <h3>{{ t('import.previewSummary', { count: preview.conversations.length, messages: messageCount }) }}</h3>
          <ul><li v-for="item in preview.conversations" :key="item.source_id">
            {{ item.title }} — {{ t('import.counts', { messages: item.message_count, branches: item.branch_count }) }}
            <small>{{ t('import.attachmentCount', { count: item.attachment_count, bytes: item.attachment_bytes }) }}</small>
            <small v-if="item.excluded_records">{{ t('import.excluded', { count: item.excluded_records }) }}</small>
          </li></ul>
          <p>{{ t('import.coverage') }}</p>
          <p>{{ t('import.attachmentsCopied') }}</p>
          <div class="toolbar"><ActionButton variant="primary" :disabled="busy || !!result" @click="save">{{ busy ? t('import.loading') : t('import.commit') }}</ActionButton>
            <ActionButton :disabled="busy" @click="revise">{{ t('import.reselect') }}</ActionButton></div>
          <p v-if="result" role="status">{{ t('import.saved', { saved: result.saved.length, messages: result.saved_messages, skipped: result.skipped.length, forgotten: result.forgotten.length }) }}</p>
          <p v-if="result">{{ t('import.attachmentsSaved', { count: result.copied_attachments }) }}</p>
        </section>

        <details class="existing"><summary>{{ t('import.existing', { count: imported.length }) }}</summary>
          <p v-if="resumedSession" role="status">
            {{ t('import.resumedSession', { title: resumedSession.title, messages: resumedSession.imported_message_count }) }}
          </p>
          <div v-for="item in imported" :key="item.source_id" class="imported-row">
            <span>{{ item.title }} · {{ item.provider }} <small v-if="item.forgotten">{{ t('import.forgotten') }}</small></span>
            <div class="imported-row-actions">
              <ActionButton compact :disabled="busy || !!item.forgotten" @click="resumeImported(item.source_id)">{{ t('import.resumeSession') }}</ActionButton>
              <ActionButton compact :disabled="busy || !!item.forgotten" @click="readOriginal(item.source_id)">{{ t('import.original') }}</ActionButton>
            </div>
          </div>
          <pre v-if="original">{{ original }}</pre>
          <ActionButton v-if="originalNext !== null" :disabled="busy" @click="readOriginal(originalId, true)">{{ t('import.more') }}</ActionButton>
        </details>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.conversation-import-overlay { position: fixed; inset: 0; z-index: 1400; background: var(--ui-dialog-backdrop); display: grid; place-items: center; padding: 20px; }
.conversation-import-dialog { width: min(760px, 100%); max-height: 90vh; overflow: auto; padding: 22px; border: 1px solid var(--ui-button-border, #475569); border-radius: 14px; background: var(--ui-dialog-background); color: var(--ui-dialog-text); box-shadow: var(--ui-dialog-shadow); }
header, .toolbar, .imported-row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
h2 { font-size: 18px; margin: 0; } h3 { font-size: 14px; }
p, label, li, summary, .toolbar, .imported-row { font-size: 13px; line-height: 1.6; }
p { color: var(--text-secondary); } .target { color: inherit; font-weight: 600; }
fieldset { display: flex; flex-wrap: wrap; gap: 12px; padding: 0; border: 0; margin: 16px 0; }
fieldset label { display: grid; flex: 1; gap: 6px; min-width: 200px; }
input[type=search], select { min-height: 36px; border: 1px solid var(--ui-control-border); border-radius: 6px; color: inherit; background: var(--ui-control-background); padding: 5px 10px; }
input[type=search] { flex: 1; min-width: 100px; }
.conversation-list { max-height: 240px; overflow: auto; border: 1px solid var(--border-light); border-radius: 8px; margin: 12px 0; }
.conversation-row { display: flex; align-items: start; gap: 9px; padding: 9px 12px; border-bottom: 1px solid var(--border-light); overflow-wrap: anywhere; }
.conversation-row:last-child { border: 0; } small { display: block; color: var(--text-secondary); }
.preview, .existing { border-top: 1px solid var(--border-light); margin-top: 18px; padding-top: 14px; }
[role=alert] { color: var(--ui-danger-text); } .notice { padding: 12px; border: 1px solid var(--border-medium); border-radius: 8px; color: var(--accent-amber); }
.imported-row { padding: 8px 0; } .imported-row span { overflow-wrap: anywhere; } .imported-row-actions { display: flex; gap: 6px; flex-shrink: 0; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; max-height: 300px; overflow: auto; font-size: 12px; background: var(--bg-secondary); padding: 12px; }
summary { cursor: pointer; }
@media (max-width: 600px) { .conversation-import-overlay { padding: 8px; } .conversation-import-dialog { padding: 14px; } .toolbar { flex-wrap: wrap; } }
</style>

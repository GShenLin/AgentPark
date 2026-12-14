<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import FieldMultiSelect from './agent-board/FieldMultiSelect.vue'
import FormTextInput from './FormTextInput.vue'
import ActionButton from './ActionButton.vue'
import { useKnowledgeSelection, type KnowledgeScope } from '../composables/useKnowledgeSelection'
import { t } from '../i18n'

const props = defineProps<{ scope: KnowledgeScope; disabled?: boolean; standalone?: boolean }>()
const emit = defineEmits<{ updated: [] }>()
const selection = useKnowledgeSelection(() => props.scope, () => emit('updated'))
const { selected, options, loading, saving, loaded, error, saved } = selection
const query = ref('')
onMounted(() => { void selection.load() })
watch(selection.key, () => { query.value = ''; void selection.load() })
watch(() => props.disabled, disabled => { if (!disabled && !loaded.value && !loading.value) void selection.load() })
</script>

<template>
  <component :is="standalone ? 'section' : 'details'" class="knowledge-scope-editor" :class="{ standalone }">
    <summary v-if="!standalone">{{ t('nodeUi.knowledge') }} <span v-if="loaded">({{ selected.length }})</span></summary>
    <div class="knowledge-scope-body">
      <p>{{ scope.group ? '勾选后，组内 Agent 自动获得知识库工具，并与 Graph 和智能体自身勾选的知识库合并。' : '勾选后，此 Graph 内的 Agent 自动获得知识库工具，并与 Group 和智能体自身勾选的知识库合并。' }} 保存后从下一次执行生效。</p>
      <div class="knowledge-scope-actions">
        <FormTextInput v-model="query" :placeholder="t('nodeUi.selectKnowledge')" aria-label="搜索知识库" />
        <ActionButton compact :disabled="disabled || loading || saving" @click="selection.load">{{ t('common.refresh') }}</ActionButton>
      </div>
      <p v-if="loading" role="status">正在加载知识库…</p>
      <fieldset v-if="loaded" :disabled="disabled || saving || loading">
        <FieldMultiSelect :label="t('nodeUi.knowledge')" :options="options" :selected-values="selected"
          :empty-text="t('nodeUi.emptyKnowledge')" :search-query="query" :reset-key="selection.key.value"
          @toggle="!disabled && selection.toggle($event)" />
      </fieldset>
      <p v-if="saving" role="status">正在保存…</p>
      <p v-else-if="saved" role="status">已保存，下次执行生效。</p>
      <p v-if="error" class="knowledge-scope-error" role="alert">{{ error }}</p>
    </div>
  </component>
</template>

<style scoped>
.knowledge-scope-editor { border: 1px solid var(--border-subtle); border-radius: 8px; margin: 10px 0; color: var(--text-primary); }
.knowledge-scope-editor.standalone { border: 0; margin: 0; }
.standalone .knowledge-scope-body { padding: 0; }
summary { cursor: pointer; padding: 12px; font-size: 13px; font-weight: 600; }
.knowledge-scope-body { display: flex; flex-direction: column; gap: 10px; padding: 0 12px 12px; }
p { margin: 0; font-size: 12px; line-height: 1.6; color: var(--text-secondary); }
.knowledge-scope-actions { display: flex; gap: 8px; }
.knowledge-scope-actions > :first-child { flex: 1; min-width: 0; }
fieldset { margin: 0; padding: 0; border: 0; min-width: 0; }
fieldset:disabled { opacity: .65; }
.knowledge-scope-error { color: var(--text-danger, #ef4444); white-space: pre-wrap; }
</style>

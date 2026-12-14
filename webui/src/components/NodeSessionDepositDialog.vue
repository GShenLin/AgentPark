<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { loadKnowledgeOptions, type KnowledgeOption } from '../knowledgeSelection'
import { depositNodeSession, type NodeSession, type SessionTarget } from '../nodeSessionsApi'
import ActionButton from './ActionButton.vue'
import FormSelect from './FormSelect.vue'

const props = defineProps<{ target: SessionTarget; session: NodeSession }>()
const emit = defineEmits<{ close: []; saved: [notice: string] }>()
const dialog = ref<HTMLDialogElement | null>(null)
const options = ref<KnowledgeOption[]>([])
const selectedId = ref('')
const selected = computed(() => options.value.find(option => option.value === selectedId.value))
const loading = ref(true)
const saving = ref(false)
const loadError = ref('')
const saveError = ref('')

async function load() {
  loading.value = true
  loadError.value = ''
  try { options.value = (await loadKnowledgeOptions()).options }
  catch (cause) { loadError.value = cause instanceof Error ? cause.message : String(cause) }
  finally { loading.value = false }
}

onMounted(() => {
  dialog.value?.showModal()
  void load()
})

function close() {
  if (saving.value) return
  dialog.value?.close()
  emit('close')
}

async function save() {
  const library = selected.value
  if (loading.value || saving.value || !library) return
  saving.value = true
  saveError.value = ''
  try {
    const result = await depositNodeSession(props.target, props.session.id, library.value)
    emit('saved', result.saved_messages ? `已向「${library.label}」新增 ${result.saved_messages} 条消息。`
      : result.skipped_messages ? `已完成的对话均已沉淀到「${library.label}」。` : '当前会话还没有已完成的对话。')
  } catch (cause) {
    saveError.value = cause instanceof Error ? cause.message : String(cause)
    return
  } finally { saving.value = false }
  close()
}
</script>

<template>
  <dialog ref="dialog" class="session-deposit-dialog" aria-label="沉淀到知识库" @cancel.prevent="close" @keydown.esc.stop>
    <form @submit.prevent="save">
      <h2>沉淀到知识库</h2>
      <p>将「{{ session.title }}」中已完成的对话原文保存到所选知识库。</p>
      <p v-if="loading" role="status">正在加载知识库…</p>
      <p v-else-if="loadError" class="deposit-error" role="alert">加载知识库失败：{{ loadError }}</p>
      <label v-else-if="options.length">目标知识库
        <FormSelect v-model="selectedId" :disabled="saving" @change="saveError = ''">
          <option value="" disabled>请选择知识库</option>
          <option v-for="option in options" :key="option.value" :value="option.value">{{ option.label }}</option>
        </FormSelect>
      </label>
      <p v-else role="status">暂无知识库，请先在设置中创建。</p>
      <p v-if="saveError" class="deposit-error" role="alert">{{ saveError }}</p>
      <footer>
        <ActionButton :disabled="saving" @click="close">取消</ActionButton>
        <ActionButton v-if="loadError" @click="load">重试</ActionButton>
        <ActionButton variant="primary" type="submit" :disabled="loading || saving || !selected">
          {{ saving ? '正在沉淀…' : '确认沉淀' }}
        </ActionButton>
      </footer>
    </form>
  </dialog>
</template>

<style scoped>
.session-deposit-dialog { width: min(420px, calc(100% - 24px)); max-height: calc(100dvh - 24px); margin: auto; padding: 16px; border: 1px solid var(--ui-dialog-border); border-radius: var(--ui-dialog-radius); background: var(--ui-dialog-background); color: var(--ui-dialog-text); box-shadow: var(--ui-dialog-shadow); }
.session-deposit-dialog::backdrop { background: var(--ui-dialog-backdrop); }
form, label { display: grid; min-width: 0; gap: 6px; }
form { gap: 12px; }
h2, p { margin: 0; overflow-wrap: anywhere; }
h2 { font-size: 16px; }
p, label { font-size: 13px; }
footer { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; }
.deposit-error { color: var(--danger-color, #dc2626); }
</style>

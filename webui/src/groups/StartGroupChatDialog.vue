<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, ref, watch } from 'vue'
import { listNodeInstanceConfigs, type GraphInfo, type NodeInstanceConfig } from '../api'
import ActionButton from '../components/ActionButton.vue'
import ConversationHeader from '../components/ConversationHeader.vue'
import ConversationWindow from '../components/ConversationWindow.vue'
import FormCheckbox from '../components/FormCheckbox.vue'
import FormSelect from '../components/FormSelect.vue'
import { t } from '../i18n'
import { supportsNodeSessions } from '../nodeSessionSupport'
import { groupApi, type AgentGroupChat } from './groupApi'

const props = defineProps<{ projects: GraphInfo[]; sourceGraphId: string; sourceNodeId: string }>()
const emit = defineEmits<{ close: []; open: [graphId: string, chat: AgentGroupChat] }>()
const graphId = ref(props.projects.some(project => project.id === props.sourceGraphId) ? props.sourceGraphId : '')
const nodes = ref<NodeInstanceConfig[]>([])
const chats = ref<AgentGroupChat[]>([])
const selected = ref<string[]>([])
const loading = ref(false)
const creating = ref(false)
const loadError = ref('')
const createError = ref('')
const refresh = ref(0)
const canCreate = computed(() => !!graphId.value && selected.value.length >= 2 && !loading.value && !loadError.value && !creating.value)

watch([graphId, refresh], async ([id], _, onCleanup) => {
  let active = true
  onCleanup(() => { active = false })
  nodes.value = []
  chats.value = []
  selected.value = []
  loadError.value = ''
  createError.value = ''
  loading.value = !!id
  if (!id) return
  try {
    const [catalog, history] = await Promise.all([listNodeInstanceConfigs(id, 0, 'board'), groupApi.listChats(id)])
    if (!active) return
    nodes.value = catalog.nodes.filter(node => supportsNodeSessions(node.type_id))
    chats.value = history.chats.reverse()
    if (id === props.sourceGraphId && nodes.value.some(node => node.node_id === props.sourceNodeId)) {
      selected.value = [props.sourceNodeId]
    }
  } catch (error) {
    if (active) loadError.value = error instanceof Error ? error.message : String(error)
  } finally {
    if (active) loading.value = false
  }
}, { immediate: true })

function select(nodeId: string, checked: boolean) {
  selected.value = checked ? [...selected.value, nodeId] : selected.value.filter(id => id !== nodeId)
}

function close() {
  if (!creating.value) emit('close')
}

async function create() {
  if (!canCreate.value) return
  const id = graphId.value
  const participants = nodes.value.filter(node => selected.value.includes(node.node_id))
  const title = `${t('groupChat.title')} · ${participants.map(node => node.DisplayName || node.node_id).join('、')}`
  creating.value = true
  createError.value = ''
  try {
    const chat = await groupApi.createChat(id, {
      name: Array.from(title).slice(0, 120).join(''),
      members: participants.map(node => ({ node_id: node.node_id, role: '' })),
    })
    emit('open', id, chat)
  } catch (error) {
    createError.value = error instanceof Error ? error.message : String(error)
  } finally {
    creating.value = false
  }
}
</script>

<template>
  <ConversationWindow size="form" :label="t('groupChat.start')" @close="close">
    <form class="group-chat-form" :aria-busy="loading || creating" @submit.prevent="create">
      <ConversationHeader :title="t('groupChat.start')" :closable="!creating" @close="close" />
      <div class="group-chat-form-body">
        <label class="group-chat-project">
          <strong>{{ t('groupChat.project') }}</strong>
          <FormSelect v-model="graphId" :disabled="creating" required>
            <option value="" disabled>{{ t('groupChat.chooseProject') }}</option>
            <option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name || project.id }}</option>
          </FormSelect>
        </label>
        <p v-if="loading" role="status">{{ t('nodeUi.loading') }}</p>
        <div v-else-if="loadError">
          <p class="group-chat-error" role="alert">{{ appErrorMessage(loadError) }}</p>
          <ActionButton compact @click="refresh++">{{ t('groupChat.reload') }}</ActionButton>
        </div>
        <fieldset v-else-if="graphId" :disabled="creating" class="group-chat-participants">
          <legend>{{ t('groupChat.participants') }}</legend>
          <p>{{ t(nodes.length < 2 ? 'groupChat.notEnough' : 'groupChat.minimum') }}</p>
          <label v-for="node in nodes" :key="node.node_id" class="group-chat-choice">
            <FormCheckbox :model-value="selected.includes(node.node_id)" @update:model-value="select(node.node_id, $event)" />
            <span>{{ node.DisplayName || node.node_id }}</span>
          </label>
        </fieldset>
        <section v-if="chats.length" class="group-chat-history" :aria-label="t('groupChat.previous')">
          <h2>{{ t('groupChat.previous') }}</h2>
          <ActionButton v-for="chat in chats" :key="chat.id" :disabled="creating" block @click="emit('open', graphId, chat)">
            {{ chat.name }}
          </ActionButton>
        </section>
        <p v-if="createError" class="group-chat-error" role="alert">{{ appErrorMessage(createError) }}</p>
      </div>
      <footer class="group-chat-form-actions">
        <ActionButton :disabled="creating" @click="close">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" type="submit" :disabled="!canCreate">{{ t(creating ? 'groupChat.creating' : 'groupChat.create') }}</ActionButton>
      </footer>
    </form>
  </ConversationWindow>
</template>

<style scoped>
.group-chat-form { display: flex; flex-direction: column; flex: 1; min-height: 0; font-size: var(--desktop-control-size); }
.group-chat-form-body { flex: 1; min-height: 0; overflow-y: auto; padding: 20px; display: grid; align-content: start; gap: 22px; }
.group-chat-project { display: grid; gap: 8px; }
.group-chat-participants { display: grid; gap: 6px; min-width: 0; margin: 0; padding: 0; border: 0; }
.group-chat-participants legend, .group-chat-history h2 { padding: 0; font: inherit; font-weight: 600; }
.group-chat-participants p { margin: 6px 0; color: var(--text-secondary); }
.group-chat-choice { display: flex; align-items: center; gap: 10px; padding: 9px 11px; border: 1px solid var(--border-light); border-radius: 8px; cursor: pointer; overflow-wrap: anywhere; }
.group-chat-history { display: grid; gap: 6px; }
.group-chat-history h2 { margin: 0 0 2px; }
.group-chat-history button { text-align: start; overflow-wrap: anywhere; }
.group-chat-error { color: var(--accent-red); overflow-wrap: anywhere; }
.group-chat-form-actions { display: flex; flex: 0 0 auto; justify-content: flex-end; gap: 8px; padding: 12px 20px; border-top: 1px solid var(--border-light); }
</style>

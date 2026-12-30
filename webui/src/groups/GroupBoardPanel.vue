<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { createVisibleInterval } from '../utils/visibleInterval'
import ConversationWindow from '../components/ConversationWindow.vue'
import ConversationHeader from '../components/ConversationHeader.vue'
import ConversationComposerDock from '../components/ConversationComposerDock.vue'
import GroupComposer from './GroupComposer.vue'
import { useMemoryFilePreview } from '../composables/useMemoryFilePreview'
import MemoryFilePreview from '../components/MemoryFilePreview.vue'
import MemoryMessageParts from '../components/MemoryMessageParts.vue'
import GroupEventAttachments from './GroupEventAttachments.vue'
import type { MessageEnvelope } from '../api'
import type { MessageResource } from '../composables/messageAttachments'
import { groupApi, type AgentGroup, type AgentGroupChat, type GroupDelivery, type GroupEvent, type GroupTask, type TaskStatus } from './groupApi'
import { memberDisplayName, type GroupNodeConfig } from './groupMentions'
import GroupMemberRole from './GroupMemberRole.vue'
import GroupPlanEditor from './GroupPlanEditor.vue'
import { useGroupScroll } from './useGroupScroll'
import GroupMessageStatus from './GroupMessageStatus.vue'
import GroupTaskList from './GroupTaskList.vue'
import KnowledgeScopeEditor from '../components/KnowledgeScopeEditor.vue'
import { t } from '../i18n'

const props = withDefaults(defineProps<{ group: AgentGroup | AgentGroupChat | null; graphId: string; projectName?: string;
  nodeConfigs?: Record<string, GroupNodeConfig>; chatOnly?: boolean; ready?: boolean; embedded?: boolean }>(), { nodeConfigs: () => ({}), chatOnly: false, ready: true, embedded: false })
const emit = defineEmits<{ close: []; updated: [] }>()
const filePreview = useMemoryFilePreview(() => null)
const refreshedChat = ref<AgentGroupChat | null>(null)
const group = computed(() => refreshedChat.value?.id === props.group?.id ? refreshedChat.value : props.group)
const groupChat = computed(() => group.value?.kind === 'chat')
const chatSubtitle = computed(() => [props.projectName || props.graphId, group.value?.members.map(member => memberLabel(member.node_id)).join(' · ')]
  .filter(Boolean).join(' / '))
const error = ref('')
const dissolving = ref(false)
const settingLeader = ref(false)
const events = ref<GroupEvent[]>([])
const deliveries = ref<GroupDelivery[]>([])
const mobileTab = ref<'tasks' | 'activity'>('activity')
const cursor = ref(0)
const hasOlder = ref(false)
const loadingOlder = ref(false)
const { body, following, onScroll, capture, restore, latest } = useGroupScroll(() => groupChat.value)
let fetchingGeneration: number | null = null
let generation = 0
const pollTimer = createVisibleInterval(() => { void refreshActivity() }, 5000)

const completed = computed(() => group.value?.tasks.filter(task => task.status === 'done').length ?? 0)
const displayEvents = computed(() => groupChat.value
  ? events.value.filter(event => ['message', 'reply', 'update'].includes(event.kind))
  : [...events.value].reverse())
const eventMessageCache = new Map<number, { text: string; actorId: string | null; envelope: MessageEnvelope }>()
function isTextEvent(event: GroupEvent) {
  return event.kind === 'message' || event.kind === 'reply' || event.kind === 'update'
}
function eventMessage(event: GroupEvent): MessageEnvelope {
  const text = String(event.payload.text ?? '')
  const cached = eventMessageCache.get(event.seq)
  if (cached && cached.text === text && cached.actorId === event.actor_id) {
    return cached.envelope
  }
  const envelope: MessageEnvelope = {
    id: `group-event-${event.seq}`,
    role: event.actor_id ? 'assistant' : 'user',
    created_at: event.created_at,
    parts: [{ type: 'text', text }],
  }
  eventMessageCache.set(event.seq, { text, actorId: event.actor_id, envelope })
  return envelope
}
const failedDelivery = computed(() => deliveries.value.filter(item => item.last_error))
const statusLabels: Record<TaskStatus, string> = { todo: '待处理', in_progress: '进行中', blocked: '受阻', done: '完成' }

async function refreshActivity() {
  const selected = group.value
  if (!selected || !props.ready) return
  const captured = generation
  if (fetchingGeneration === captured) return
  fetchingGeneration = captured
  const initial = cursor.value === 0
  try {
    const [history, delivery, chat] = await Promise.all([
      groupApi.events(props.graphId, selected.id, cursor.value, { latest: initial }), groupApi.deliveries(props.graphId, selected.id),
      selected.kind === 'chat' ? groupApi.getChat(props.graphId, selected.id) : null,
    ])
    if (captured !== generation) return
    if (chat) refreshedChat.value = chat
    const position = capture()
    const byId = new Map(events.value.map(event => [event.seq, event]))
    for (const event of history.events) byId.set(event.seq, event)
    events.value = [...byId.values()].sort((a, b) => a.seq - b.seq)
    cursor.value = Math.max(cursor.value, history.cursor)
    deliveries.value = delivery.deliveries
    error.value = ''
    if (initial) hasOlder.value = history.has_older
    await restore(position, initial)
  } catch (reason) {
    if (captured === generation) error.value = String(reason instanceof Error ? reason.message : reason)
  } finally { if (fetchingGeneration === captured) fetchingGeneration = null }
}

async function loadOlder() {
  const selected = group.value, el = body.value
  if (!selected || !el || loadingOlder.value) return
  const captured = generation
  loadingOlder.value = true
  following.value = false
  try {
    const result = await groupApi.events(props.graphId, selected.id, 0, { before: events.value[0]?.seq })
    if (captured !== generation) return
    const position = capture()
    events.value = [...new Map([...result.events, ...events.value].map(e => [e.seq, e])).values()].sort((a,b) => a.seq-b.seq)
    hasOlder.value = result.has_older
    await restore(position)
  } catch (reason) { if (captured === generation) error.value = String(reason) }
  finally { if (captured === generation) loadingOlder.value = false }
}
async function onSent() { mobileTab.value = 'activity'; await refreshActivity(); await latest() }

async function setLeader(nodeId: string) {
  const selected = group.value
  if (!selected || !props.ready || props.chatOnly || settingLeader.value || dissolving.value) return
  const captured = generation
  settingLeader.value = true; error.value = ''
  try {
    await groupApi.setLeader(props.graphId, selected.id, { expected_leader_id: selected.leader_id, leader_id: nodeId })
    if (captured === generation) emit('updated')
  } catch (reason) {
    if (captured === generation) error.value = reason instanceof Error ? reason.message : String(reason)
  } finally { if (captured === generation) settingLeader.value = false }
}

async function dissolveGroup() {
  const selected = group.value
  if (!selected || !props.ready || props.chatOnly || dissolving.value) return
  const captured = generation
  dissolving.value = true
  error.value = ''
  try {
    await groupApi.dissolve(props.graphId, selected.id, selected.revision)
    if (captured !== generation) return
    emit('close')
    emit('updated')
  } catch (reason) {
    if (captured === generation) error.value = reason instanceof Error ? reason.message : String(reason)
  } finally { if (captured === generation) dissolving.value = false }
}

watch([() => props.group?.id, () => props.graphId], () => {
  generation += 1
  pollTimer.stop()
  refreshedChat.value = null
  eventMessageCache.clear()
  events.value = []; deliveries.value = []; cursor.value = 0; mobileTab.value = 'activity'; error.value = ''
  following.value = true; hasOlder.value = false; loadingOlder.value = false; dissolving.value = false; settingLeader.value = false
  if (group.value) { void refreshActivity(); pollTimer.start() }
}, { immediate: true })
watch(() => props.group, () => { void refreshActivity() })
watch(() => props.ready, ready => { generation++; dissolving.value = false; settingLeader.value = false; if (ready) void refreshActivity() })
onBeforeUnmount(() => { generation += 1; pollTimer.stop() })

function memberLabel(nodeId: string) {
  return memberDisplayName(nodeId, props.nodeConfigs)
}

function eventRecipients(event: GroupEvent): string[] {
  const list = event.payload.recipient_ids
  if (Array.isArray(list) && list.length) return list.map(String)
  if (typeof event.payload.recipient_id === 'string' && event.payload.recipient_id) return [event.payload.recipient_id]
  return []
}

function memberStateLabel(state?: string) {
  const labels: Record<string, string> = { working: '正在处理', idle: '空闲', stop: '已暂停', pending: '等待处理' }
  return state ? labels[state] || state : '状态加载中'
}

function eventText(event: GroupEvent) {
  if (event.kind === 'message' || event.kind === 'reply' || event.kind === 'update') return String(event.payload.text)
  if (event.kind === 'member_renamed') return `${event.payload.old_node_id} 更名为 ${event.payload.node_id}`
  if (event.kind === 'group_leader_changed') return `${memberLabel(String(event.payload.leader_id || ''))} 已设为组长`
  if (event.kind === 'member_role_updated') {
    const member = event.payload.member as { node_id: string; role: string }
    return `${memberLabel(member.node_id)} 的角色更新为：${member.role || '未设角色'}`
  }
  const task = event.payload.task as GroupTask | undefined
  if (task) return `${task.title} · ${event.kind === 'task_ready' ? '前置任务已完成' : statusLabels[task.status]}`
  const labels: Record<string, string> = { group_created: '创建组', group_updated: '更新计划', member_joined: '成员加入', member_left: '成员离组', member_restored: '撤销删除，恢复组员与任务', group_visibility_changed: '组历史设为私有' }
  return labels[event.kind] ?? event.kind
}
</script>

<template>
  <ConversationWindow v-if="group" class="group-board-panel" :floating="!embedded" :embedded="embedded" :label="group.name" @close="emit('close')">
    <ConversationHeader :title="group.name" :subtitle="groupChat ? chatSubtitle : `共享任务面板 · ${completed}/${group.tasks.length} 任务完成`" @close="emit('close')" />
    <nav v-if="!groupChat" class="group-mobile-tabs" aria-label="组面板栏目">
      <button :aria-pressed="mobileTab === 'tasks'" @click="mobileTab = 'tasks'">任务 {{ group.tasks.length - completed }}</button>
      <button :aria-pressed="mobileTab === 'activity'" @click="mobileTab = 'activity'">组内动态</button>
    </nav>
    <div class="group-board-columns" :class="{ 'group-chat-columns': groupChat }" :data-mobile-tab="mobileTab">
      <section v-if="group.kind !== 'chat'" class="group-tasks-column" aria-label="任务栏">
        <GroupTaskList :key="`${graphId}:${group.id}`" :graph-id="graphId" :group="group" :events="events" :deliveries="deliveries"
          :node-configs="nodeConfigs" :ready="ready" @updated="emit('updated'); refreshActivity()" />
        <KnowledgeScopeEditor v-if="!chatOnly" :scope="{ graphId, group }" :disabled="!ready || dissolving"
          @updated="emit('updated')" />
        <details class="group-team-details">
          <summary>成员与计划 · {{ group.members.length }} 位成员</summary>
          <GroupPlanEditor v-if="!chatOnly" :key="`${graphId}:${group.id}`" :graph-id="graphId" :group="group" @updated="emit('updated')" />
          <div class="group-members">
            <article v-for="member in group.members" :key="member.node_id"><strong>{{ memberLabel(member.node_id) }} <small v-if="group.leader_id === member.node_id" class="group-leader-badge">组长</small></strong><span>{{ memberStateLabel(nodeConfigs[member.node_id]?.state) }}</span>
              <GroupMemberRole v-if="!chatOnly" :key="`${graphId}:${group.id}:${member.node_id}`" :graph-id="graphId" :group-id="group.id" :member="member" @updated="emit('updated')">
                <button v-if="group.leader_id !== member.node_id" type="button"
                  :disabled="!ready || settingLeader || dissolving" :aria-label="`将 ${memberLabel(member.node_id)} 设为组长`"
                  title="组消息默认只发给组长，权限与其他成员相同" @click="setLeader(member.node_id)">设为组长</button>
              </GroupMemberRole>
              <p>{{ group.tasks.filter(task => task.owner_id === member.node_id && task.status === 'in_progress').map(task => task.title).join('；') || (nodeConfigs[member.node_id]?.state === 'working' ? '正在处理消息' : '暂无进行中的任务') }}</p>
            </article>
          </div>
        </details>
      </section>
      <section class="group-activity-column" :aria-label="groupChat ? t('groupChat.transcript') : '组内动态栏'">
        <header v-if="!groupChat" class="group-column-heading">
          <div><h3>组内动态</h3><span>最新在上</span></div>
          <div class="group-heading-actions">
            <button type="button" :disabled="!ready || dissolving" @click="refreshActivity">刷新动态</button>
            <button v-if="!chatOnly" type="button" class="group-dissolve" :disabled="!ready || dissolving"
              title="解散分组，保留组内智能体和历史记录" @click="dissolveGroup">{{ dissolving ? '解散中…' : '解散组' }}</button>
          </div>
        </header>
        <button v-if="!following && !groupChat" class="group-latest" @click="latest">回到最新 ↑</button>
        <div ref="body" class="group-board-body" @scroll="onScroll"><div class="group-board-content">
          <button v-if="hasOlder && groupChat" :disabled="loadingOlder" @click="loadOlder">{{ loadingOlder ? '加载中…' : '加载更早记录' }}</button>
          <p v-if="!displayEvents.length" class="group-muted">{{ groupChat ? t('groupChat.empty') : '暂无动态' }}</p>
          <article v-for="event in displayEvents" :key="event.seq" :data-event-seq="event.seq" class="group-event">
            <div class="group-event-head">{{ event.actor_id ? memberLabel(event.actor_id) : '用户' }} <span>{{ event.created_at }}<template v-if="event.kind === 'reply' && (event.payload.task_ids as string[] | undefined)?.length"> · 任务答复</template><template v-if="event.kind === 'update'"> · 共享动态（不唤醒）</template><template v-if="eventRecipients(event).length"> → {{ eventRecipients(event).map(memberLabel).join('、') }}</template></span></div>
            <MemoryMessageParts
              v-if="isTextEvent(event)"
              class="group-event-body"
              :message="eventMessage(event)"
              :markdown-preview="true"
              :show-actions="false"
              :file-context="event.actor_id ? { graphId, nodeId: event.actor_id } : null"
            />
            <p v-else class="group-event-system">{{ eventText(event) }}</p>
            <GroupEventAttachments :resources="(event.payload.attachments || []) as MessageResource[]" :node-id="event.actor_id || undefined" :graph-id="graphId" />
            <GroupMessageStatus v-if="!event.actor_id && ['message', 'task_created', 'task_updated', 'task_ready'].includes(event.kind)" :deliveries="deliveries.filter(item => item.event_seq === event.seq)" :node-configs="nodeConfigs" />
          </article>
          <button v-if="hasOlder && !groupChat" :disabled="loadingOlder" @click="loadOlder">{{ loadingOlder ? '加载中…' : '加载更早记录' }}</button>
          <details v-if="failedDelivery.length" class="group-delivery-errors"><summary>{{ failedDelivery.length }} 条通知有错误记录</summary><p v-for="item in failedDelivery" :key="`${item.event_seq}:${item.node_id}`">{{ memberLabel(item.node_id) }} · #{{ item.event_seq }} · {{ appErrorMessage(item.last_error) }}</p></details>
        </div></div>
        <button v-if="!following && groupChat" class="group-latest" @click="latest">{{ t('groupChat.latest') }}</button>
      </section>
    </div>
    <ConversationComposerDock><template #status><p v-if="error" class="group-error" role="alert">{{ appErrorMessage(error) }}</p></template><GroupComposer :key="`${graphId}:${group.id}`" :graph-id="graphId" :group-id="group.id" :members="group.members" :leader-id="group.leader_id" :node-configs="nodeConfigs" :group-chat="groupChat" :ready="ready && !settingLeader && !dissolving" @sent="onSent" /></ConversationComposerDock>
  </ConversationWindow>
  <MemoryFilePreview :preview="filePreview" />
</template>

<style scoped src="./groupBoard.css"></style>

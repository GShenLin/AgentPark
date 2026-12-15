<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, ref } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import MessageComposer from '../components/MessageComposer.vue'
import { useMessageAttachments } from '../composables/useMessageAttachments'
import { attachmentResource, type MessageAttachment } from '../composables/messageAttachments'
import { useAudioRecorder } from '../composables/useAudioRecorder'
import { createBrowserUuid } from '../utils/browserId'
import { t } from '../i18n'
import { groupApi, type GroupMember, type GroupMessage } from './groupApi'
import {
  buildGroupMentionOptions,
  memberDisplayName,
  resolveGroupMentions,
  type GroupNodeConfig,
} from './groupMentions'

const props = withDefaults(defineProps<{
  graphId: string
  groupId: string
  members: GroupMember[]
  leaderId: string | null
  nodeConfigs?: Record<string, GroupNodeConfig>
  ready?: boolean
  groupChat?: boolean
}>(), { ready: true, nodeConfigs: () => ({}) })
const emit = defineEmits<{ sent: [] }>()
const composer = ref<InstanceType<typeof MessageComposer> | null>(null)
const text = ref(''), error = ref(''), sending = ref(false)
const files = ref<MessageAttachment[]>([])
const intent = ref<'action' | 'update'>('action')
const recipient = ref(props.groupChat ? 'all' : 'leader')
const attachments = useMessageAttachments({ text, attachments: files,
  context: () => `${props.graphId}:${props.groupId}`, onError: message => { error.value = message } })
const audio = useAudioRecorder()
let request: GroupMessage | null = null

function labelFor(nodeId: string) {
  return memberDisplayName(nodeId, props.nodeConfigs)
}

const mentionOptions = computed(() =>
  intent.value === 'action' ? buildGroupMentionOptions(props.members, props.leaderId, props.nodeConfigs) : [],
)
const mentionRouting = computed(() =>
  intent.value === 'action'
    ? resolveGroupMentions(text.value, props.members, props.nodeConfigs)
    : ({ kind: 'none' } as const),
)
const selectedMember = computed(() => recipient.value.startsWith('member:') ? recipient.value.slice(7) : null)
const validRecipient = computed(() => {
  if (mentionRouting.value.kind === 'all') return props.members.length > 0
  if (mentionRouting.value.kind === 'members') return mentionRouting.value.nodeIds.length > 0
  return recipient.value === 'all'
    ? props.members.length > 0
    : props.members.some(member =>
      member.node_id === (recipient.value === 'leader' ? props.leaderId : selectedMember.value))
})
const canSend = computed(() => !!(text.value.trim() || files.value.length) && !audio.recording.value
  && (intent.value === 'update' || validRecipient.value))
const sendLabel = computed(() => {
  if (intent.value === 'update') return '发布动态'
  if (mentionRouting.value.kind === 'all') return '广播给全组'
  if (mentionRouting.value.kind === 'members') {
    const labels = mentionRouting.value.nodeIds.map(labelFor)
    return labels.length <= 2 ? `发送给 ${labels.join('、')}` : `发送给 ${labels[0]} 等 ${labels.length} 位成员`
  }
  if (props.groupChat) return t('groupChat.send')
  if (recipient.value === 'all') return '广播给全组'
  if (recipient.value === 'leader') return `发送给组长${props.leaderId ? ` ${labelFor(props.leaderId)}` : ''}`
  return `发送给 ${labelFor(selectedMember.value!)}`
})
const placeholderText = computed(() => {
  if (props.groupChat) return `${t('groupChat.input')}（输入 @ 可点名指定成员）`
  if (intent.value === 'update') return '记录进展或补充资料，不需要成员回复…'
  return '向选定成员发布任务，输入 @ 可点名指定成员或 @everyone，也可添加或粘贴图片、文件…'
})

async function record() {
  error.value = ''
  try {
    if (!audio.recording.value) await audio.start()
    else await attachments.addFiles([await audio.stop()])
  } catch (reason) { error.value = reason instanceof Error ? reason.message : String(reason) }
}

async function send() {
  if (!canSend.value || sending.value || attachments.isUploading.value) return
  if (!props.ready) { error.value = '正在恢复连接，草稿已保留，请连接恢复后发送。'; return }
  const submittedDraft = JSON.stringify([text.value, files.value])
  let recipient_id: string | undefined
  let recipient_ids: string[] | undefined
  let broadcast_reason: string | undefined
  if (intent.value === 'action') {
    if (mentionRouting.value.kind === 'all') {
      broadcast_reason = '用户通过 @everyone 发送给全组成员'
    } else if (mentionRouting.value.kind === 'members') {
      if (mentionRouting.value.nodeIds.length === 1) recipient_id = mentionRouting.value.nodeIds[0]
      else recipient_ids = [...mentionRouting.value.nodeIds]
    } else if (selectedMember.value) {
      recipient_id = selectedMember.value
    } else if (recipient.value === 'all') {
      broadcast_reason = '用户选择发送给全组成员'
    }
  }
  const content = {
    text: text.value.trim(),
    attachments: files.value.map(file => attachmentResource(file, 'group_composer')),
    intent: intent.value,
    recipient_id,
    recipient_ids,
    broadcast_reason,
  }
  const previousContent = request && {
    text: request.text,
    attachments: request.attachments,
    intent: request.intent,
    recipient_id: request.recipient_id,
    recipient_ids: request.recipient_ids,
    broadcast_reason: request.broadcast_reason,
  }
  if (!request || JSON.stringify(previousContent) !== JSON.stringify(content)) {
    request = { ...content, request_id: createBrowserUuid() }
  }
  sending.value = true; error.value = ''
  try {
    await groupApi.send(props.graphId, props.groupId, request)
    if (JSON.stringify([text.value, files.value]) === submittedDraft) {
      text.value = ''; files.value = []
    }
    request = null
    emit('sent')
  } catch (reason) { error.value = reason instanceof Error ? reason.message : String(reason) }
  finally { sending.value = false }
}
</script>

<template>
  <div class="group-composer">
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
    <div v-if="!groupChat || mentionRouting.kind !== 'none'" class="group-routing">
      <template v-if="!groupChat">
        <label>消息类型<select v-model="intent" :disabled="sending"><option value="action">请求处理</option><option value="update">共享动态（不唤醒成员）</option></select></label>
        <label v-if="intent === 'action'" :class="{ 'is-overridden': mentionRouting.kind !== 'none' }"
          :title="mentionRouting.kind !== 'none' ? '当前消息已通过 @ 指定发送对象，默认接收人仅在未写 @ 时生效' : undefined">
          接收人<select v-model="recipient" :disabled="sending">
            <option value="leader">组长{{ leaderId ? ` · ${labelFor(leaderId)}` : '（暂无组员）' }}</option>
            <option value="all">全组成员</option>
            <option v-for="member in members" :key="member.node_id" :value="`member:${member.node_id}`">{{ labelFor(member.node_id) }}</option>
          </select>
        </label>
        <span v-else>仅记录到组内动态，不启动智能体。</span>
      </template>
      <div v-if="intent === 'action' && mentionRouting.kind !== 'none'" class="mention-targets" role="status">
        <span>按 @ 定向唤醒：</span>
        <strong v-if="mentionRouting.kind === 'all'" class="mention-chip">@everyone（全组成员）</strong>
        <strong v-for="nodeId in mentionRouting.kind === 'members' ? mentionRouting.nodeIds : []" :key="nodeId" class="mention-chip">@{{ labelFor(nodeId) }}</strong>
      </div>
      <span v-else-if="!groupChat && intent === 'action'" class="mention-hint">输入 @ 可点名指定成员或 @everyone</span>
    </div>
    <p v-if="intent === 'action' && !validRecipient" role="alert">{{ groupChat ? t('groupChat.noParticipants') : recipient === 'leader' ? '组内暂无组长，请先添加成员。' : '接收人已离组，请重新选择。' }}</p>
    <MessageComposer ref="composer" v-model:input-text="text" :attachments="files" :can-send="canSend"
      :sending="sending" :is-uploading-files="attachments.isUploading.value"
      :group-mentions="mentionOptions"
      :title="groupChat ? t('groupChat.transcript') : '组内消息'" :placeholder="placeholderText"
      :send-label="sending ? '发送中…' : sendLabel"
      :audio-input-enabled="true" :audio-recording="audio.recording.value" :audio-recording-supported="audio.supported.value"
      @toggle-audio-recording="record" @add-files="attachments.addFiles" @drop-input="attachments.drop"
      @paste-input="attachments.paste" @remove-attachment="attachments.remove" @send="send">
      <template #actions>
        <ActionButton v-if="intent === 'action' && members.length > 0" :disabled="sending"
          title="插入 @ 指定唤醒智能体（支持同时 @ 多位成员或 @everyone）"
          @click="composer?.insertAtCaret('@')">@ 成员</ActionButton>
      </template>
    </MessageComposer>
  </div>
</template>

<style scoped>
.group-composer { min-width: 0; max-height: 38dvh; overflow: auto; }
.group-routing { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 14px; margin-bottom: 8px; font-size: 13px; }
.group-routing label { display: flex; align-items: center; gap: 8px; }
.group-routing label.is-overridden { opacity: .62; }
.group-routing select { max-width: 230px; padding: 5px 8px; }
.group-routing span { color: var(--text-muted); }
.mention-targets { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; font-size: 12px; }
.mention-chip { padding: 2px 7px; border-radius: 999px; background: color-mix(in srgb, var(--text-accent) 14%, transparent); color: var(--text-accent); font-weight: 600; }
.mention-hint { font-size: 12px; }
p { color: var(--accent-red); margin: 0 0 8px; overflow-wrap: anywhere; }
</style>

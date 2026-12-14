<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, ref } from 'vue'
import MessageComposer from '../components/MessageComposer.vue'
import { useMessageAttachments } from '../composables/useMessageAttachments'
import { attachmentResource, type MessageAttachment } from '../composables/messageAttachments'
import { useAudioRecorder } from '../composables/useAudioRecorder'
import { createBrowserUuid } from '../utils/browserId'
import { t } from '../i18n'
import { groupApi, type GroupMember, type GroupMessage } from './groupApi'

const props = withDefaults(defineProps<{ graphId: string; groupId: string; members: GroupMember[]; leaderId: string | null; ready?: boolean; groupChat?: boolean }>(), { ready: true })
const emit = defineEmits<{ sent: [] }>()
const text = ref(''), error = ref(''), sending = ref(false)
const files = ref<MessageAttachment[]>([])
const intent = ref<'action' | 'update'>('action')
const recipient = ref(props.groupChat ? 'all' : 'leader')
const attachments = useMessageAttachments({ text, attachments: files,
  context: () => `${props.graphId}:${props.groupId}`, onError: message => { error.value = message } })
const audio = useAudioRecorder()
let request: GroupMessage | null = null
const selectedMember = computed(() => recipient.value.startsWith('member:') ? recipient.value.slice(7) : null)
const validRecipient = computed(() => recipient.value === 'all' ? props.members.length > 0 : props.members.some(member =>
  member.node_id === (recipient.value === 'leader' ? props.leaderId : selectedMember.value)))
const canSend = computed(() => !!(text.value.trim() || files.value.length) && !audio.recording.value
  && (intent.value === 'update' || validRecipient.value))
const sendLabel = computed(() => props.groupChat ? t('groupChat.send') : intent.value === 'update' ? '发布动态' : recipient.value === 'all' ? '广播给全组'
  : recipient.value === 'leader' ? `发送给组长${props.leaderId ? ` ${props.leaderId}` : ''}` : `发送给 ${selectedMember.value}`)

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
  const content = { text: text.value.trim(), attachments: files.value.map(file => attachmentResource(file, 'group_composer')),
    intent: intent.value, recipient_id: intent.value === 'action' && selectedMember.value ? selectedMember.value : undefined,
    broadcast_reason: intent.value === 'action' && recipient.value === 'all' ? '用户选择发送给全组成员' : undefined }
  const previousContent = request && { text: request.text, attachments: request.attachments,
    intent: request.intent, recipient_id: request.recipient_id, broadcast_reason: request.broadcast_reason }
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
    <div v-if="!groupChat" class="group-routing">
      <label>消息类型<select v-model="intent" :disabled="sending"><option value="action">请求处理</option><option value="update">共享动态（不唤醒成员）</option></select></label>
      <label v-if="intent === 'action'">接收人<select v-model="recipient" :disabled="sending"><option value="leader">组长{{ leaderId ? ` · ${leaderId}` : '（暂无组员）' }}</option><option value="all">全组成员</option><option v-for="member in members" :key="member.node_id" :value="`member:${member.node_id}`">{{ member.node_id }}</option></select></label>
      <span v-else>仅记录到组内动态，不启动智能体。</span>
    </div>
    <p v-if="intent === 'action' && !validRecipient" role="alert">{{ groupChat ? t('groupChat.noParticipants') : recipient === 'leader' ? '组内暂无组长，请先添加成员。' : '接收人已离组，请重新选择。' }}</p>
    <MessageComposer v-model:input-text="text" :attachments="files" :can-send="canSend"
      :sending="sending" :is-uploading-files="attachments.isUploading.value"
      :title="groupChat ? t('groupChat.transcript') : '组内消息'" :placeholder="groupChat ? t('groupChat.input') : intent === 'update' ? '记录进展或补充资料，不需要成员回复…' : '向选定成员发布任务，也可添加或粘贴图片、文件…'"
      :send-label="sending ? '发送中…' : sendLabel"
      :audio-input-enabled="true" :audio-recording="audio.recording.value" :audio-recording-supported="audio.supported.value"
      @toggle-audio-recording="record" @add-files="attachments.addFiles" @drop-input="attachments.drop"
      @paste-input="attachments.paste" @remove-attachment="attachments.remove" @send="send" />
  </div>
</template>

<style scoped>
.group-composer { min-width: 0; max-height: 38dvh; overflow: auto; }
.group-routing { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; margin-bottom: 8px; font-size: 13px; }
.group-routing label { display: flex; align-items: center; gap: 8px; }
.group-routing select { max-width: 230px; padding: 5px 8px; }
.group-routing span { color: var(--text-muted); }
p { color: var(--accent-red); margin: 0 0 8px; overflow-wrap: anywhere; }
</style>

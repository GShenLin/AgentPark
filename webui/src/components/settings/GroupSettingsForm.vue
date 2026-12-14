<script setup lang="ts">
import { t } from '../../i18n'
import { computed } from 'vue'
import ActionButton from '../ActionButton.vue'
import FormCheckbox from '../FormCheckbox.vue'

const props = defineProps<{
  data: Record<string, unknown>; defaults: Record<string, unknown>; disabled?: boolean
}>()
const emit = defineEmits<{ 'update:data': [value: Record<string, unknown>] }>()
const toolFields = [
  ['group_board', '读取任务看板'], ['group_board_detail', '读取看板详情'],
  ['group_events', '读取组内动态'], ['group_send_message', '向成员交接工作'],
  ['group_post_update', '记录进展'], ['group_broadcast_message', '广播行动请求'],
  ['group_create_task', '创建任务'], ['group_update_task', '更新与完成任务'],
] as const
const mainFields = [
  ['context_prompt', '成员协作提示词', '每次 Agent 执行时注入，指导任务分工、依赖处理、交接和结束本轮工作。'],
  ['notification_prompt', '通知处理提示词', '智能体收到 Group 通知时使用，指导如何处理任务和消息、如何回复。'],
] as const
const policy = computed(() => props.data.task_notifications as { assignment: boolean; dependency_ready: boolean })
const tools = computed(() => props.data.tool_prompts as Record<string, string>)
const valid = computed(() => mainFields.every(([key]) => typeof props.data[key] === 'string')
  && policy.value != null && typeof policy.value.assignment === 'boolean' && typeof policy.value.dependency_ready === 'boolean'
  && tools.value != null && toolFields.every(([key]) => typeof tools.value[key] === 'string'))
function setValue(key: string, value: unknown) { emit('update:data', { ...props.data, [key]: value }) }
function setTool(key: string, value: string) { setValue('tool_prompts', { ...tools.value, [key]: value }) }
function resetTool(key: string) { setTool(key, (props.defaults.tool_prompts as Record<string, string>)[key]!) }
</script>

<template>
  <section v-if="valid" class="group-settings-form" :aria-label="t('settingsDetail.groupSettings')">
    <header>
      <div><h2>{{ t('settings.groups') }}</h2><p>{{ t('settingsDetail.groupTaskHint') }}</p></div>
      <ActionButton compact :disabled="disabled" @click="emit('update:data', { ...defaults })">{{ t('settingsContent.groupSettings.resetAll') }}</ActionButton>
    </header>
    <p class="scope-note">{{ t('settingsContent.groupSettings.saveEffect') }}</p>

    <section class="policy-section" aria-labelledby="group-notification-heading">
      <h3 id="group-notification-heading">{{ t('settingsContent.groupSettings.progress') }}</h3>
      <label class="policy-row">
        <FormCheckbox :model-value="policy.assignment" :disabled="disabled"
          @update:model-value="setValue('task_notifications', { ...policy, assignment: $event })" />
        <span>{{ t('settingsContent.groupSettings.notifyOwner') }}<small>{{ t('settingsContent.groupSettings.queueWhenReady') }}</small></span>
      </label>
      <label class="policy-row">
        <FormCheckbox :model-value="policy.dependency_ready" :disabled="disabled"
          @update:model-value="setValue('task_notifications', { ...policy, dependency_ready: $event })" />
        <span>{{ t('settingsContent.groupSettings.notifySuccessor') }}<small>{{ t('settingsContent.groupSettings.advanceSuccessor') }}</small></span>
      </label>
      <p>{{ t('settingsContent.groupSettings.notificationsHelp') }}</p>
    </section>

    <details v-for="[key, title, help] in mainFields" :key="key">
      <summary>{{ title }}</summary>
      <div class="prompt-body">
        <p>{{ help }}</p>
        <textarea :value="data[key] as string" :aria-label="title" :disabled="disabled" rows="12" maxlength="32000"
          @input="setValue(key, ($event.target as HTMLTextAreaElement).value)" />
        <ActionButton compact :disabled="disabled" @click="setValue(key, defaults[key])">{{ t('settingsContent.groupSettings.restoreField') }}</ActionButton>
      </div>
    </details>

    <details>
      <summary>{{ t('settingsContent.groupSettings.toolPrompts', { count: toolFields.length }) }}</summary>
      <div class="prompt-body">
        <p>{{ t('settingsContent.groupSettings.promptHelp') }}</p>
        <details v-for="[key, title] in toolFields" :key="key">
          <summary>{{ title }}</summary>
          <div class="prompt-body">
            <textarea :value="tools[key]" :aria-label="title" :disabled="disabled" rows="6" maxlength="32000"
              @input="setTool(key, ($event.target as HTMLTextAreaElement).value)" />
            <ActionButton compact :disabled="disabled" @click="resetTool(key)">{{ t('settingsContent.groupSettings.restoreField') }}</ActionButton>
          </div>
        </details>
      </div>
    </details>
    <p>{{ t('settingsContent.groupSettings.restoreHelp') }}</p>
  </section>
  <p v-else role="alert">{{ t('settingsDetail.groupDraftInvalid') }}</p>
</template>

<style scoped>
.group-settings-form { display: flex; flex-direction: column; gap: 14px; }
header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }
h2, h3 { margin: 0 0 8px; color: var(--text-primary); }
h2 { font-size: 18px; } h3 { font-size: 14px; }
p, small { color: var(--text-secondary); line-height: 1.6; font-size: 12px; }
p { margin: 0; } small { display: block; margin-top: 4px; }
.scope-note { padding: 12px; background: var(--bg-secondary); border-radius: 8px; }
.policy-section, details { flex-shrink: 0; border: 1px solid var(--border-subtle); border-radius: 10px; }
.policy-section { padding: 16px; }
.policy-row { display: flex; align-items: flex-start; gap: 10px; margin: 14px 0; font-size: 13px; color: var(--text-primary); }
.policy-row input { margin-top: 3px; }
summary { padding: 14px; cursor: pointer; font-size: 14px; font-weight: 600; color: var(--text-primary); }
.prompt-body { display: flex; flex-direction: column; align-items: stretch; gap: 12px; padding: 0 14px 14px; }
.prompt-body > button { align-self: flex-end; }
textarea { box-sizing: border-box; width: 100%; resize: vertical; min-height: 120px; padding: 12px; border: 1px solid var(--border-subtle); border-radius: 8px; background: var(--bg-primary); color: var(--text-primary); font: inherit; font-size: 13px; line-height: 1.65; }
textarea:focus-visible { outline: 2px solid var(--text-accent); outline-offset: 2px; }
@media (max-width: 600px) { header { flex-direction: column; } }
</style>

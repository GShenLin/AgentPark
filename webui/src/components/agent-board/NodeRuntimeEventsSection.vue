<script setup lang="ts">
import { t } from '../../i18n'

import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import NodeAppendFilePickerSheet from './NodeAppendFilePickerSheet.vue'
import NodeEventDeliveryFields from './NodeEventDeliveryFields.vue'
import { actionLabel, eventLabel } from '../../runtimeEventsConfig'
import type { RuntimeEventRule } from '../../api'
import { useNodeRuntimeEvents } from './useNodeRuntimeEvents'
import type { NodeCard } from './context'

const CONTEXT_ROLE_LABELS: Record<string, string> = {
  developer: 'nodeUi.developer',
  system: 'nodeUi.system',
  user: 'nodeUi.user',
  assistant: 'nodeUi.assistant',
}

const props = defineProps<{ node: Pick<NodeCard, 'id'>; graphId: string }>()
const emit = defineEmits<{ error: [message: string] }>()
const {
  loading, applying, status, eventNodes, eventOptions, actionOptions, contextRoleOptions,
  profileOptions, selectingFile, appendFilePickerOpen, appendFilePickerDraft,
  appendFilePickerSelected, appendFilePickerFiles, appendFilePickerLoading,
  targetOptions, appendFilePaths, appendFileLabel, availableEventsFor, refreshEvents,
  addEventNode, updateEvent, addHandler, updateHandler, updateAction, chooseAppendFile,
  closeAppendFilePicker, confirmAppendFile, addProfile, updateProfile, deleteProfile,
  deleteHandler, deleteEventNode
} = useNodeRuntimeEvents(props, message => emit('error', message))

function configurationHint(handler: RuntimeEventRule) {
  if (handler.action === 'context.append_file' && !appendFilePaths(handler.params?.paths).length) return t('nodeUi.selectContextFirst')
  if (handler.action === 'node.send' && !handler.target) return t('nodeUi.nodeSendConfigure')
  return ''
}
</script>

<template>
  <section class="runtime-events-section">
    <div class="section-head">
      <div>
        <div class="section-title">{{ t('nodeUi.eventsTitle') }}</div>
        <div class="section-subtitle">{{ t('nodeUi.eventsHelp') }}</div>
      </div>
      <div class="section-actions">
        <ActionButton compact :disabled="loading || applying" @click="refreshEvents">{{ loading ? t('nodeUi.loading') : t('nodeUi.refresh') }}</ActionButton>
        <ActionButton variant="primary" icon compact :disabled="loading || applying" :title="t('nodeUi.addEvent')" :aria-label="t('nodeUi.addEvent')" @click="addEventNode">+</ActionButton>
      </div>
    </div>

    <div v-if="status" class="event-status">{{ status }}</div>
    <div v-if="loading" class="empty-hint">{{ t('nodeUi.loadingEvents') }}</div>
    <div v-else-if="eventNodes.length" class="event-node-list">
      <div v-for="(eventNode, eventIndex) in eventNodes" :key="eventNode.event" class="event-node">
        <div class="event-column">
          <span v-if="!eventOptions.includes(eventNode.event)" class="existing-value">{{ eventNode.event }}</span>
          <FormSelect v-else :model-value="eventNode.event" compact :disabled="applying" :aria-label="t('nodeUi.event')" @change="updateEvent(eventIndex, $event)">
            <option v-for="event in availableEventsFor(eventIndex)" :key="event" :value="event">{{ eventLabel(event) }}</option>
          </FormSelect>
          <DangerButton icon :disabled="applying" :aria-label="t('nodeUi.deleteEvent')" :title="t('nodeUi.deleteEvent')" @click="deleteEventNode(eventIndex)">×</DangerButton>
        </div>

        <div class="handler-column">
          <div class="handler-head">
            <span>{{ t('nodeUi.handler') }}</span>
            <ActionButton variant="primary" icon compact :disabled="applying" :title="t('nodeUi.addHandler')" :aria-label="t('nodeUi.addHandler')" @click="addHandler(eventIndex)">+</ActionButton>
          </div>
          <div v-if="eventNode.handlers.length" class="handler-list">
            <div v-for="(handler, handlerIndex) in eventNode.handlers" :key="handlerIndex" class="handler-row">
              <span v-if="!actionOptions.includes(handler.action)" class="existing-value">{{ actionLabel(handler.action) }}</span>
              <FormSelect v-else :model-value="handler.action" compact :disabled="applying" :aria-label="t('nodeUi.handler')" @change="updateAction(eventIndex, handlerIndex, $event)">
                <option v-for="action in actionOptions" :key="action" :value="action">{{ actionLabel(action) }}</option>
              </FormSelect>
              <div v-if="handler.action === 'node.dispatch'" class="profile-list">
                <div v-for="(selectedProfileId, profileIndex) in handler.params?.profile_ids || []" :key="`${selectedProfileId}/${profileIndex}`" class="profile-row">
                  <FormSelect :model-value="selectedProfileId" compact :disabled="applying" :aria-label="t('nodeUi.handlerAgent')" @change="updateProfile(eventIndex, handlerIndex, profileIndex, $event)">
                    <option v-for="profileId in profileOptions" :key="profileId" :value="profileId" :disabled="profileId !== selectedProfileId && (handler.params?.profile_ids || []).includes(profileId)">{{ profileId }}</option>
                  </FormSelect>
                  <DangerButton icon :disabled="applying" :aria-label="t('nodeUi.deleteProfile')" :title="t('nodeUi.deleteProfile')" @click="deleteProfile(eventIndex, handlerIndex, profileIndex)">×</DangerButton>
                </div>
                <ActionButton compact :disabled="applying" @click="addProfile(eventIndex, handlerIndex)">+ {{ t('nodeUi.loadProfile') }}</ActionButton>
              </div>
              <div v-else-if="handler.action === 'context.append_file'" class="append-file-field">
                <ActionButton
                  class="append-file-btn"
                  compact
                  :disabled="applying || selectingFile === `${eventIndex}/${handlerIndex}`"
                  :title="appendFilePaths(handler.params?.paths).join('\n') || t('nodeUi.contextFiles')"
                  @click="chooseAppendFile(eventIndex, handlerIndex)"
                >{{ selectingFile === `${eventIndex}/${handlerIndex}` ? t('nodeUi.selecting') : appendFileLabel(handler.params?.paths) }}</ActionButton>
                <FormSelect
                  :model-value="String(handler.params?.role || 'developer')"
                  compact
                  :disabled="applying"
                  :aria-label="t('nodeUi.contextRole')"
                  @change="updateHandler(eventIndex, handlerIndex, { params: { ...(handler.params || {}), role: $event } })"
                >
                  <option v-for="role in contextRoleOptions" :key="role" :value="role">{{ (CONTEXT_ROLE_LABELS[role] ? t(CONTEXT_ROLE_LABELS[role]) : role) }}</option>
                </FormSelect>
              </div>
              <NodeEventDeliveryFields v-else-if="handler.action === 'node.send'" :graph-id="graphId" :node-id="node.id"
                :event="eventNode.event" :rule="handler" :disabled="applying" @save="updateHandler(eventIndex, handlerIndex, $event)" />
              <FormSelect v-else :model-value="handler.target" compact :disabled="applying" :aria-label="t('nodeUi.handlerTarget')" @change="updateHandler(eventIndex, handlerIndex, { target: $event })">
                <option v-for="target in targetOptions(handler.action)" :key="target" :value="target">{{ target }}</option>
              </FormSelect>
              <div class="handler-controls">
                <div class="handler-enable-wrap">
                  <label
                    v-if="eventNode.event === 'WorkPersisted'"
                    class="handler-condition"
                    :title="t('nodeUi.onlyWhenFilesChangedHint')"
                  >
                    <FormCheckbox
                      :model-value="handler.only_when_files_changed === true"
                      :disabled="applying"
                      :aria-label="t('nodeUi.onlyWhenFilesChanged')"
                      @update:model-value="updateHandler(eventIndex, handlerIndex, { only_when_files_changed: $event })"
                    />
                    <span>{{ t('nodeUi.onlyWhenFilesChanged') }}</span>
                  </label>
                  <label
                    class="handler-enabled"
                    :class="{ disabled: configurationHint(handler) }"
                    :title="configurationHint(handler) || t('nodeUi.handlerEnabledHint')"
                  >
                    <FormCheckbox
                      :model-value="handler.enabled !== false"
                      :disabled="applying || !!configurationHint(handler)"
                      :aria-label="t('nodeUi.enableHandler', { action: actionLabel(handler.action) })"
                      @update:model-value="updateHandler(eventIndex, handlerIndex, { enabled: $event })"
                    />
                    <span>{{ t('nodeUi.enabled') }}</span>
                  </label>
                  <span v-if="configurationHint(handler)" class="handler-config-hint">{{ configurationHint(handler) }}</span>
                </div>
                <DangerButton icon :disabled="applying" :aria-label="t('nodeUi.deleteHandler')" :title="t('nodeUi.deleteHandler')" @click="deleteHandler(eventIndex, handlerIndex)">×</DangerButton>
              </div>
            </div>
          </div>
          <div v-else class="empty-handler">{{ t('nodeUi.noHandlers') }}</div>
        </div>
      </div>
    </div>
    <div v-else class="empty-state">
      <span>{{ t('nodeUi.noEvents') }}</span>
      <ActionButton variant="primary" compact :disabled="applying" @click="addEventNode">{{ t('nodeUi.addEventPlus') }}</ActionButton>
    </div>

    <NodeAppendFilePickerSheet
      v-if="appendFilePickerOpen"
      v-model:custom-path="appendFilePickerDraft"
      v-model:selected-paths="appendFilePickerSelected"
      :files="appendFilePickerFiles"
      :loading="appendFilePickerLoading"
      :saving="applying"
      @close="closeAppendFilePicker"
      @confirm="confirmAppendFile"
    />
  </section>
</template>

<style scoped>
.runtime-events-section {
  container: runtime-events / inline-size;
  --event-border: var(--theme-panel-node-side-editor-input-border, #dce4ef);
  --event-text: var(--theme-panel-node-side-editor-input-text, #20314a);
  --event-muted: var(--theme-panel-node-side-editor-text-secondary, #687b94);
  --form-control-border: var(--event-border);
  --form-control-background: var(--theme-panel-node-side-editor-input-background, #fff);
  --form-control-text: var(--event-text);
  --form-control-focus: var(--theme-panel-node-side-editor-input-focus-border, #4269c7);
  color: var(--event-text);
  display: flex; flex-direction: column; gap: 10px; flex: 0 0 auto; border-top: 1px solid var(--event-border); padding-top: 12px; }
.section-head, .section-actions, .handler-head, .event-column { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.section-title { font-size: 13px; font-weight: 700; color: var(--event-text); }
.section-subtitle, .empty-hint, .empty-handler { margin-top: 2px; color: var(--event-muted); font-size: 11px; }
.event-node-list, .handler-list { display: flex; flex-direction: column; gap: 8px; }
.event-node { display: grid; grid-template-columns: minmax(130px, 0.7fr) minmax(0, 2fr); gap: 10px; border: 1px solid var(--event-border); border-radius: 8px; padding: 8px; }
.event-column { align-items: flex-start; }
.event-column .form-select { flex: 1; }
.handler-column { min-width: 0; border-left: 1px solid var(--event-border); padding-left: 10px; }
.handler-head { margin-bottom: 8px; color: var(--event-muted); font-size: 11px; }
.handler-row { display: grid; grid-template-columns: minmax(118px, 0.9fr) minmax(132px, 1.1fr) auto; gap: 8px; align-items: start; border: 1px solid var(--event-border); border-radius: 8px; padding: 8px; background: color-mix(in srgb, var(--form-control-background) 65%, transparent); }
.handler-controls { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-height: 32px; }
.handler-enable-wrap { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 8px; min-width: 0; }
.handler-config-hint { color: var(--event-muted); font-size: 11px; line-height: 1.35; }
.existing-value { overflow-wrap: anywhere; font-size: 12px; }
.profile-list, .profile-row { display: flex; gap: 6px; align-items: center; }
.profile-list { flex-direction: column; align-items: stretch; }
.profile-row .form-select { flex: 1; }
.append-file-field { display: grid; grid-template-columns: minmax(0, 1fr) minmax(105px, 0.45fr); gap: 6px; }
.append-file-btn { min-width: 0; overflow: hidden; text-align: left; text-overflow: ellipsis; }
.handler-enabled, .handler-condition { display: inline-flex; align-items: center; gap: 5px; color: var(--event-text); cursor: pointer; font-size: 11px; white-space: nowrap; }
.handler-enabled.disabled { cursor: default; opacity: 0.55; }
.empty-handler { border: 1px dashed var(--event-border); border-radius: 7px; padding: 9px; }
.empty-state { display: flex; align-items: center; justify-content: space-between; gap: 10px; border: 1px dashed var(--event-border); border-radius: 8px; color: var(--event-muted); font-size: 12px; padding: 10px; }
.event-status { border: 1px solid rgba(45, 212, 191, 0.24); border-radius: 8px; background: rgba(15, 118, 110, 0.14); color: var(--event-text); font-size: 12px; padding: 8px 10px; }
@container runtime-events (max-width: 620px) {
  .event-node, .handler-row { grid-template-columns: 1fr; }
  .handler-column { border-left: 0; border-top: 1px solid var(--event-border); padding: 10px 0 0; }
  .handler-controls { border-top: 1px solid var(--event-border); padding-top: 8px; }
}
</style>

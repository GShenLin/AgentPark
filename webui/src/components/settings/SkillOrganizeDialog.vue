<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { computed, ref } from 'vue'
import { moveTargets, operateSkill, type SkillEntry, type SkillOperation } from '../../skillsApi'
import { useDialogLifecycle } from '../../composables/useDialogLifecycle'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import FormSelect from '../FormSelect.vue'

const props = defineProps<{ action: 'create_folder' | 'move' | 'delete'; entry?: SkillEntry; entries: SkillEntry[]; current: string; rootId: string; sourcePath: string }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const dialog = ref<HTMLElement | null>(null)
const parent = ref(props.entry ? props.entry.parent : props.current)
const name = ref(props.entry?.path.split('/').slice(-1)[0] || '')
const busy = ref(false)
const error = ref('')
const targets = computed(() => moveTargets(props.entries, props.entry?.path || ''))
const title = computed(() => ({ create_folder: '新建分类文件夹', move: '整理 · 移动或重命名', delete: '移入回收区' })[props.action])
const blocked = computed(() => props.action !== 'create_folder' && !!props.entry?.used_by.length)
function close() { if (!busy.value) emit('close') }
useDialogLifecycle(dialog, ref(true), close)
async function save() {
  busy.value = true; error.value = ''
  try {
    let operation: SkillOperation
    if (props.action === 'create_folder') operation = { root_id: props.rootId, action: props.action, parent: parent.value, name: name.value }
    else if (props.action === 'delete') operation = { root_id: props.rootId, action: props.action, path: props.entry!.path }
    else operation = { root_id: props.rootId, action: props.action, path: props.entry!.path, parent: parent.value, name: name.value }
    await operateSkill(operation)
    emit('saved')
  } catch (e) { error.value = e instanceof Error ? e.message : String(e) }
  finally { busy.value = false }
}
</script>

<template>
  <div class="skill-overlay" @click.self="close">
    <form ref="dialog" class="skill-dialog skill-organize-dialog" role="dialog" aria-modal="true" aria-labelledby="skill-organize-title" tabindex="-1" @submit.prevent="save">
      <header class="skill-dialog-head"><h2 id="skill-organize-title">{{ title }}</h2><ActionButton compact :disabled="busy" @click="close">{{ t('common.cancel') }}</ActionButton></header>
      <div class="skill-detail-body">
        <p class="skill-path">{{ t('settingsContent.skills.loadingFrom') }}{{ sourcePath }}</p>
        <p v-if="entry" class="skill-path">{{ entry.path }}</p>
        <template v-if="action === 'delete'"><p>{{ t('settingsContent.skills.removeFolderHelp') }}</p><p v-if="entry?.kind === 'folder'">{{ t('settingsContent.skills.folderContents', { skills: entry.skill_count, folders: entry.folder_count }) }}</p><p>{{ t('settingsContent.skills.restoreHelp') }}</p></template>
        <template v-else>
          <label class="skill-form-field">{{ action === 'move' ? t('settingsContent.skills.destinationFolder') : t('settingsContent.skills.parentFolder') }}<FormSelect v-model="parent" :disabled="busy || blocked"><option value="">{{ t('settingsContent.skills.root') }}</option><option v-for="target in targets" :key="target.path" :value="target.path">{{ target.path.split('/').join(' / ') }}</option></FormSelect></label>
          <label class="skill-form-field">{{ t('settingsContent.skills.folderName') }}<FormTextInput v-model="name" required pattern="[A-Za-z0-9.][A-Za-z0-9_.\-]*" :disabled="busy || blocked" :placeholder="t('settingsContent.skills.folderExamples')" /></label>
          <p class="skill-muted">{{ t('settingsContent.skills.nameRules') }}</p>
          <p v-if="action === 'move'">{{ t('settingsContent.skills.moveHelp') }}</p>
        </template>
        <div v-if="blocked" class="skill-notice"><strong>{{ t('settingsContent.skills.removeReferences') }}</strong><p>{{ t('settingsContent.skills.referenceHelp') }}</p><ul><li v-for="location in entry?.used_by" :key="location" class="skill-path">{{ location }}</li></ul></div>
        <p v-if="error" class="skill-error" role="alert">{{ appErrorMessage(error) }}</p>
        <footer class="skill-dialog-actions"><ActionButton type="submit" variant="primary" :disabled="busy || blocked">{{ busy ? t('settingsContent.skills.processing') : action === 'delete' ? t('settingsContent.skills.confirmTrash') : t('common.save') }}</ActionButton></footer>
      </div>
    </form>
  </div>
</template>

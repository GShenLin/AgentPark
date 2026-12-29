<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onMounted, ref } from 'vue'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import SkillFolderTree from './SkillFolderTree.vue'
import SkillDetailDialog from './SkillDetailDialog.vue'
import SkillOrganizeDialog from './SkillOrganizeDialog.vue'
import SkillSourcesSettings from './SkillSourcesSettings.vue'
import { localizedSkill } from '../../i18n/skillCopy'
import { useCatalogRefresh } from '../../composables/useCatalogChanges'
import { listSkills, operateSkill, skillView, type SkillCatalog, type SkillEntry, type SkillSource } from '../../skillsApi'

const catalog = ref<SkillCatalog | null>(null)
const selectedRoot = ref('')
const current = ref('')
const query = ref('')
const loading = ref(false)
const error = ref('')
const message = ref('')
const detail = ref<SkillEntry | null>(null)
const editing = ref<{ action: 'create_folder' | 'move' | 'delete'; entry?: SkillEntry; rootId: string } | null>(null)
const sources = computed(() => catalog.value?.sources || [])
const source = computed(() => sources.value.find(item => item.id === selectedRoot.value))
const editingSource = computed(() => sources.value.find(item => item.id === editing.value?.rootId))
const allEntries = computed(() => sources.value.flatMap(item => item.entries))
const entries = computed(() => source.value?.entries || allEntries.value)
const sourceKind = (entry: SkillEntry) => sources.value.find(item => item.id === entry.root_id)?.kind
const skillCopy = (entry: SkillEntry) => localizedSkill(sourceKind(entry), entry.name, entry.description)
const visible = computed(() => {
  if (query.value.trim()) return skillView(allEntries.value, '', query.value, entry => {
    if (entry.kind === 'folder') return ''
    const { title, description } = skillCopy(entry)
    return `${title} ${description}`
  })
  if (!source.value) return allEntries.value.filter(entry => entry.kind === 'skill')
  return skillView(entries.value, current.value, '')
})
const folders = computed(() => visible.value.filter(entry => entry.kind === 'folder'))
const skills = computed(() => visible.value.filter(entry => entry.kind === 'skill').map(entry => ({ entry, display: skillCopy(entry) })))
const total = computed(() => allEntries.value.filter(entry => entry.kind === 'skill').length)
const trash = computed(() => sources.value.flatMap(item => item.trash.map(record => ({ ...record, rootId: item.id, label: item.label }))))
const breadcrumbs = computed(() => current.value.split('/').filter(Boolean).map((name, index, parts) => ({ name, path: parts.slice(0, index + 1).join('/') })))
const currentEntry = computed(() => source.value?.entries.find(entry => entry.path === current.value))
const count = (item: SkillSource) => item.entries.filter(entry => entry.kind === 'skill').length
const sourceLabel = (id: string) => sources.value.find(item => item.id === id)?.label || ''
function navigate(path: string, rootId = selectedRoot.value) { selectedRoot.value = rootId; current.value = path; query.value = '' }
function organize(action: 'create_folder' | 'move' | 'delete', entry?: SkillEntry) {
  const rootId = entry?.root_id || source.value?.id || sources.value[0]?.id
  if (rootId) editing.value = { action, entry, rootId }
}
let refreshSeq = 0
async function refresh() {
  const seq = ++refreshSeq
  loading.value = true; error.value = ''
  try {
    const next = await listSkills()
    if (seq !== refreshSeq) return
    catalog.value = next
    if (selectedRoot.value && !source.value) navigate('', '')
    if (current.value && !source.value?.entries.some(entry => entry.path === current.value)) current.value = ''
  } catch (e) { if (seq === refreshSeq) error.value = e instanceof Error ? e.message : String(e) }
  finally { if (seq === refreshSeq) loading.value = false }
}
useCatalogRefresh('skills', () => refresh())
async function saved() {
  const action = editing.value?.action
  editing.value = null
  message.value = action === 'delete' ? '已移入回收区，可在页面底部恢复。' : '已保存，技能列表已更新。'
  await refresh()
}
async function restore(rootId: string, id: string) {
  loading.value = true; error.value = ''; message.value = ''
  try { await operateSkill({ root_id: rootId, action: 'restore', trash_id: id }); message.value = '已恢复到原来的文件夹。'; await refresh() }
  catch (e) { error.value = e instanceof Error ? e.message : String(e) }
  finally { loading.value = false }
}
onMounted(refresh)
</script>

<template>
  <section class="skills-panel" :aria-busy="loading">
    <header class="skills-head">
      <div><h2>{{ t('settingsContent.skills.title') }} <span class="skill-total">{{ total }}</span></h2><p>{{ t('settingsContent.skills.description') }}</p></div>
      <div class="skill-actions"><ActionButton :disabled="loading || !sources.length" @click="organize('create_folder')">{{ t('settingsContent.skills.newFolder') }}</ActionButton><ActionButton :disabled="loading" @click="refresh">{{ loading ? '刷新中…' : t('common.refresh') }}</ActionButton></div>
    </header>
    <SkillSourcesSettings :sources="sources" @changed="refresh" />
    <div class="skill-search"><FormTextInput v-model="query" type="search" :placeholder="t('settingsContent.skills.searchHint')" :aria-label="t('settingsContent.skills.search')" /><span class="skill-muted">{{ t('settingsContent.skills.searchAll') }}</span></div>
    <p v-if="error" class="skill-error" role="alert">{{ appErrorMessage(error) }}</p><p v-if="message" class="skill-status" role="status">{{ message }}</p>
    <p v-if="catalog?.usage_error" class="skill-error" role="alert">{{ t('settingsContent.skills.usageCheckFailed') }}{{ appErrorMessage(catalog.usage_error) }}</p>
    <div class="skill-browser">
      <aside class="skill-sidebar">
        <strong>{{ t('settingsContent.skills.source') }}</strong>
        <button class="skill-root" :class="{ selected: !selectedRoot }" @click="navigate('', '')"><span>{{ t('settingsContent.skills.all') }}</span><small>{{ total }}</small></button>
        <template v-for="item in sources" :key="item.id">
          <button class="skill-root" :title="item.path" :class="{ selected: selectedRoot === item.id && !current }" @click="navigate('', item.id)"><span>{{ item.label }}</span><small>{{ count(item) }}</small></button>
          <SkillFolderTree v-if="selectedRoot === item.id" :entries="item.entries" :current="current" @navigate="navigate($event, item.id)" />
        </template>
      </aside>
      <main class="skill-content">
        <nav class="skill-breadcrumbs" :aria-label="t('settingsContent.skills.folderPath')">
          <button @click="navigate('', '')">{{ t('settingsContent.skills.all') }}</button>
          <template v-if="source"><span>/</span><button @click="navigate('')">{{ source.label }}</button></template>
          <template v-for="crumb in breadcrumbs" :key="crumb.path"><span>/</span><button @click="navigate(crumb.path)">{{ crumb.name }}</button></template>
          <span v-if="query.trim()">{{ t('settingsContent.skills.allSearchResults') }}</span>
        </nav>
        <div v-if="!selectedRoot && !query.trim()" class="skill-folder-grid">
          <article v-for="item in sources" :key="item.id" class="skill-folder-card">
            <button class="skill-folder-open" @click="navigate('', item.id)"><span class="skill-folder-icon" aria-hidden="true">▱</span><span><strong>{{ item.label }}</strong><small>{{ count(item) }} {{ t('settingsContent.skills.countUnit') }}</small><span class="skill-path">{{ item.path }}</span></span><span aria-hidden="true">›</span></button>
            <p v-if="item.error" class="skill-error">{{ appErrorMessage(item.error) }}</p><p v-else-if="!item.exists" class="skill-muted">{{ t('settingsContent.skills.directoryMissing') }}</p>
          </article>
        </div>
        <p v-if="source?.error" class="skill-error" role="alert">{{ appErrorMessage(source.error) }}</p>
        <div v-if="currentEntry && !query.trim()" class="skill-current-folder">
          <div><h3>{{ currentEntry.name }}</h3><span>{{ currentEntry.skill_count }} {{ t('settingsContent.skills.countWithDot') }} {{ currentEntry.folder_count }} {{ t('settingsContent.skills.folderCountUnit') }}</span></div>
          <div class="skill-actions"><ActionButton compact @click="organize('move', currentEntry)">{{ t('settingsContent.skills.organizeFolder') }}</ActionButton><ActionButton compact @click="organize('delete', currentEntry)">{{ t('settingsContent.skills.delete') }}</ActionButton></div>
          <p v-if="currentEntry.error" class="skill-error">{{ appErrorMessage(currentEntry.error) }}</p>
        </div>
        <template v-if="folders.length">
          <h3 class="skill-section-label">{{ t('settingsContent.skills.folder') }} <small>{{ folders.length }}</small></h3>
          <div class="skill-folder-grid">
            <article v-for="folder in folders" :key="`${folder.root_id}:${folder.path}`" class="skill-folder-card">
              <button class="skill-folder-open" @click="navigate(folder.path, folder.root_id)"><span class="skill-folder-icon" aria-hidden="true">▱</span><span><strong>{{ folder.name }}</strong><small>{{ folder.skill_count }} {{ t('settingsContent.skills.countWithDot') }} {{ folder.folder_count }} {{ t('settingsContent.skills.folderCountUnit') }}</small><span v-if="query.trim()" class="skill-path">{{ sourceLabel(folder.root_id) }} · {{ folder.path }}</span></span><span aria-hidden="true">›</span></button>
              <p v-if="folder.error" class="skill-error">{{ appErrorMessage(folder.error) }}</p>
              <div class="skill-card-actions"><button @click="organize('move', folder)">{{ t('settingsContent.skills.organize') }}</button><button @click="organize('delete', folder)">{{ t('settingsContent.skills.delete') }}</button></div>
            </article>
          </div>
        </template>
        <template v-if="skills.length">
          <h3 class="skill-section-label">{{ query.trim() ? t('settingsContent.skills.matching') : t('settingsContent.skills.skillList') }} <small>{{ skills.length }}</small></h3>
          <div class="skill-card-grid">
            <article v-for="{ entry: skill, display } in skills" :key="`${skill.root_id}:${skill.path}`" class="skill-card">
              <button class="skill-card-open" @click="detail = skill"><span class="skill-card-heading"><span class="skill-monogram" aria-hidden="true">{{ display.title.slice(0, 2).toUpperCase() }}</span><strong>{{ display.title }}</strong><small v-if="skill.version">v{{ skill.version }}</small></span><span class="skill-description">{{ display.description || t('settingsContent.skills.emptyDescription') }}</span><span class="skill-path">{{ skill.path }}</span></button>
              <p v-if="skill.error" class="skill-error">{{ t('settingsContent.skills.invalidFormat') }}</p>
              <p v-if="skill.shadowed_by" class="skill-muted">{{ t('settingsContent.skills.preferredSource') }}{{ skill.shadowed_by }}</p>
              <div class="skill-card-footer"><span class="skill-muted">{{ sourceLabel(skill.root_id) }}{{ skill.used_by.length ? ` · ${skill.used_by.length} 处引用` : '' }}</span><div class="skill-card-actions"><button @click="detail = skill">{{ t('settingsContent.skills.details') }}</button><button @click="organize('move', skill)">{{ t('settingsContent.skills.organize') }}</button><button @click="organize('delete', skill)">{{ t('settingsContent.skills.delete') }}</button></div></div>
            </article>
          </div>
        </template>
        <div v-if="!visible.length && !loading && !error && !source?.error" class="skill-empty"><strong>{{ query.trim() ? t('settingsContent.skills.noMatches') : t('settingsContent.skills.emptyFolder') }}</strong><p>{{ query.trim() ? t('settingsContent.skills.changeSearch') : t('settingsContent.skills.organizeHint') }}</p><ActionButton v-if="query.trim()" compact @click="query = ''">{{ t('settingsContent.skills.clearSearch') }}</ActionButton></div>
      </main>
    </div>
    <details v-if="trash.length" class="skill-trash"><summary>{{ t('settingsContent.skills.trash') }} {{ trash.length }} 项</summary><div v-for="item in trash" :key="`${item.rootId}:${item.id}`" class="skill-trash-row"><span class="skill-path">{{ item.label }} · {{ item.path }}</span><ActionButton compact :disabled="loading" @click="restore(item.rootId, item.id)">{{ t('settingsContent.skills.restore') }}</ActionButton></div></details>
    <p v-if="source" class="skill-root-path">{{ source.label }} · {{ source.path }}</p>
    <SkillDetailDialog v-if="detail" :entry="detail" :source-kind="sourceKind(detail)" @close="detail = null" />
    <SkillOrganizeDialog v-if="editing && editingSource" :action="editing.action" :entry="editing.entry" :entries="editingSource.entries" :current="selectedRoot === editing.rootId ? current : ''" :root-id="editing.rootId" :source-path="editingSource.path" @close="editing = null" @saved="saved" />
  </section>
</template>

<style src="./SkillsSettingsPanel.css"></style>

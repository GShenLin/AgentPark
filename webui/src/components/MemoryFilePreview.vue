<script setup lang="ts">
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import { t } from '../i18n'
import DialogCloseButton from './DialogCloseButton.vue'
import type { MemoryFilePreviewController } from '../composables/useMemoryFilePreview'
import type { TextFileEditorController } from '../composables/useTextFileEditor'
import { documentFilePath, localFileLinkFromHref } from './memoryFileLinks'
import { renderMarkdownText } from './memoryMarkdown'
import { useMarkdownInteractions } from '../composables/useMarkdownInteractions'
import MarkdownInteractionDialogs from './MarkdownInteractionDialogs.vue'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import ImageLightbox from './ImageLightbox.vue'
import ImagePreview from './ImagePreview.vue'
import MarkdownEditorToolbar from './markdown-editor/MarkdownEditorToolbar.vue'
import type MarkdownEditorComponent from './markdown-editor/MarkdownEditor.vue'
import type { MarkdownFormatAction } from './markdown-editor/types'
import { isMarkdownFilePath } from './markdown-editor/types'

const MarkdownEditor = defineAsyncComponent(() => import('./markdown-editor/MarkdownEditor.vue'))

const props = defineProps<{
  preview: MemoryFilePreviewController
  editor?: TextFileEditorController
  embedded?: boolean
  editing?: boolean
}>()

const panel = ref<HTMLElement | null>(null)
const body = ref<HTMLElement | null>(null)
const markdownEditorRef = ref<InstanceType<typeof MarkdownEditorComponent> | null>(null)
const source = ref(false)

const open = computed(() => !!props.preview.path.value)
const location = computed(() => props.preview.location.value)
const markdown = computed(() => isMarkdownFilePath(props.preview.path.value))
const managedMarkdown = computed(() => Boolean(props.editor && props.editor.isMarkdown.value && props.editor.textReady.value))
const managedMarkdownEditing = computed(() => managedMarkdown.value && props.editor!.markdownMode.value !== 'reading')
const managedPlainEditing = computed(() => Boolean(props.editor && !props.editor.isMarkdown.value && props.editor.plainEditing.value))
const activeEditing = computed(() => Boolean(props.editing || managedPlainEditing.value))
const imageOpen = computed(() => open.value && props.preview.kind.value === 'image'
  && !props.preview.loading.value && !props.preview.error.value && !activeEditing.value)
const name = computed(() => props.preview.path.value.split(/[\\/]/).pop() || props.preview.path.value)

const rendered = computed(() => {
  if (managedMarkdown.value) {
    if (props.editor!.markdownMode.value !== 'reading') return ''
    return renderMarkdownText(props.editor!.draft.value, {
      context: props.preview.getContext(),
      documentPath: props.preview.path.value,
    })
  }
  if (!markdown.value || source.value) return ''
  return renderMarkdownText(props.preview.content.value, {
    context: props.preview.getContext(),
    documentPath: props.preview.path.value,
  })
})

const sourceLines = computed(() => {
  const { kind, loading, error, content } = props.preview
  if (managedMarkdown.value) return null
  if (!location.value || (markdown.value && !source.value) || kind.value !== 'text' || loading.value || error.value) return null
  return content.value.split(/\r\n|\n|\r/)
})
const targetLine = computed(() => location.value && sourceLines.value && location.value.line <= sourceLines.value.length ? location.value.line : undefined)

function requestClose() {
  if (props.editor && !props.editor.confirmLeave()) return
  props.preview.close()
}

function navigateChecked(targetPath: string, targetLocation?: typeof location.value) {
  if (props.editor && !props.editor.confirmLeave()) return
  return props.preview.navigate(targetPath, targetLocation)
}

function handleEditorFormat(action: MarkdownFormatAction) {
  markdownEditorRef.value?.runFormat(action)
}

function handleEditorOpenLink(href: string) {
  const local = localFileLinkFromHref(href)
  if (local) {
    const resolved = props.preview.path.value ? documentFilePath(local.path, props.preview.path.value) : local.path
    void navigateChecked(resolved, local.location)
    return
  }
  if (/^https?:\/\//i.test(href)) {
    const anchor = document.createElement('a')
    anchor.href = href
    anchor.target = '_blank'
    anchor.rel = 'noopener noreferrer'
    anchor.click()
  }
}

function handlePlainKeydown(event: KeyboardEvent) {
  if (!props.editor) return
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    void props.editor.save()
  }
}

watch([() => props.preview.path.value, location], () => { source.value = !!location.value }, { immediate: true })
// 内容读取并渲染后再定位，不能在打开弹窗时按行高估算。
watch([body, sourceLines, targetLine], ([container, , line]) => {
  if (!container) return
  const target = line === undefined ? null : container.querySelector(`[data-line="${line}"]`)
  if (target) target.scrollIntoView({ block: 'center', inline: 'nearest' })
  else container.scrollTop = 0
}, { flush: 'post' })
useDialogLifecycle(panel, computed(() => open.value && !imageOpen.value && !props.embedded), requestClose)

const markdownInteractions = useMarkdownInteractions({
  documentPath: () => props.preview.path.value,
  openFile: (path, loc) => navigateChecked(path, loc),
})
</script>

<template>
  <Teleport to="body" :disabled="embedded">
    <div v-if="open && (!imageOpen || embedded)" :class="embedded ? 'file-preview-inline' : 'file-preview-backdrop'" @mousedown.self="!embedded && requestClose()">
      <aside ref="panel" class="file-preview" :role="embedded ? undefined : 'dialog'" :aria-modal="embedded ? undefined : 'true'" :aria-label="t('memory.file.preview')" :tabindex="embedded ? undefined : -1">
        <header class="file-preview-header">
          <div class="file-preview-title">
            <strong :title="name">{{ name }}</strong>
            <small :title="preview.path.value">{{ preview.path.value }}</small>
          </div>
          <div class="file-preview-actions">
            <slot name="actions" />
            <button v-if="!activeEditing && !managedMarkdown && markdown && preview.kind.value === 'text' && !preview.loading.value && !preview.error.value" class="file-preview-action" type="button" @click="source = !source">{{ t(source ? 'memory.file.showPreview' : 'memory.file.showSource') }}</button>
            <button v-if="preview.canOpenContainingFolder.value" class="file-preview-action" type="button" :disabled="preview.openingContainingFolder.value" @click="preview.openContainingFolder()">{{ t('memory.file.openContainingFolder') }}</button>
            <a v-if="preview.downloadHref.value" class="file-preview-action" :href="preview.downloadHref.value" download>{{ t('memory.file.download') }}</a>
            <span v-if="!embedded" class="file-preview-close-wrap">
              <DialogCloseButton :aria-label="t('memory.file.closePreview')" @click="requestClose()" />
            </span>
          </div>
        </header>

        <MarkdownEditorToolbar
          v-if="managedMarkdown && editor"
          :mode="editor.markdownMode.value"
          :dirty="editor.dirty.value"
          :saving="editor.saving.value"
          :saved-notice="editor.savedNotice.value"
          :auto-save="editor.autoSave.value"
          :read-only="editor.readOnly.value"
          @update:mode="editor.setMarkdownMode($event)"
          @update:auto-save="editor.setAutoSave($event)"
          @format="handleEditorFormat"
          @save="editor.save()"
          @revert="editor.revert()"
        />

        <p v-if="preview.containingFolderError.value" class="file-preview-action-error" role="alert">{{ t('memory.file.openContainingFolderFailed', { error: preview.containingFolderError.value }) }}</p>
        <p v-if="editor?.saveError.value" class="file-preview-action-error is-save-error" role="alert">{{ editor.saveError.value }}</p>

        <div
          ref="body"
          class="file-preview-body"
          :class="{
            'file-preview-editing': activeEditing,
            'file-preview-markdown-live': managedMarkdownEditing,
            'file-preview-image': imageOpen,
          }"
        >
          <slot v-if="editing" name="editor" />
          <textarea
            v-else-if="managedPlainEditing && editor"
            :value="editor.draft.value"
            class="file-preview-plain-editor"
            :aria-label="t('common.edit')"
            :disabled="editor.saving.value"
            spellcheck="false"
            @input="editor.updateDraft(($event.target as HTMLTextAreaElement).value)"
            @keydown="handlePlainKeydown"
          />
          <p v-else-if="preview.loading.value" role="status">{{ t('memory.file.reading') }}</p>
          <div v-else-if="preview.error.value" role="alert"><strong>{{ t('memory.file.previewFailed') }}</strong><p>{{ preview.error.value }}</p><button class="file-preview-action" type="button" @click="preview.navigate(preview.path.value, location)">{{ t('memory.file.retry') }}</button></div>
          <ImagePreview v-else-if="imageOpen" :src="preview.rawHref.value" :alt="name" :file-name="name" @error="preview.mediaFailed" />
          <audio v-else-if="preview.kind.value === 'audio'" controls :src="preview.rawHref.value" @error="preview.mediaFailed" />
          <video v-else-if="preview.kind.value === 'video'" class="file-preview-media" controls :src="preview.rawHref.value" @error="preview.mediaFailed" />
          <iframe v-else-if="preview.kind.value === 'pdf'" class="file-preview-pdf" :src="preview.rawHref.value" :title="t('memory.file.pdfPreview')"></iframe>
          <p v-else-if="preview.kind.value === 'download'">{{ t('memory.file.downloadOnly') }}</p>
          <MarkdownEditor
            v-else-if="managedMarkdownEditing && editor"
            ref="markdownEditorRef"
            :model-value="editor.draft.value"
            :mode="editor.markdownMode.value === 'source' ? 'source' : 'live'"
            :document-path="preview.path.value"
            :file-context="preview.getContext()"
            :read-only="editor.readOnly.value"
            :highlight-line="location"
            @update:model-value="editor.updateDraft($event)"
            @save="editor.save()"
            @open-link="handleEditorOpenLink"
            @preview-image="markdownInteractions.previewImage.value = $event"
          />
          <article v-else-if="markdown && (managedMarkdown || !source)" class="file-preview-markdown" v-html="rendered" @click="markdownInteractions.handleClick"></article>
          <template v-else-if="sourceLines && location">
            <p v-if="targetLine === undefined" role="status">{{ t('memory.file.lineOutsidePreview', { line: location.line }) }}</p>
            <pre class="file-preview-source"><span v-for="(text, index) in sourceLines" :key="index" class="file-preview-line"
              :data-line="index + 1" :class="{ 'is-target': targetLine !== undefined && index + 1 >= targetLine && index + 1 <= (location.endLine ?? targetLine) }">{{ text }}</span></pre>
          </template>
          <pre v-else>{{ preview.content.value }}</pre>
        </div>
      </aside>
    </div>
  </Teleport>
  <ImageLightbox v-if="imageOpen && !embedded" open :src="preview.rawHref.value" :alt="name" :file-name="name" @close="requestClose()">
    <template #actions>
      <slot name="actions" />
      <button v-if="preview.canOpenContainingFolder.value" class="file-preview-action" type="button" :disabled="preview.openingContainingFolder.value" @click="preview.openContainingFolder()">{{ t('memory.file.openContainingFolder') }}</button>
    </template>
    <template #feedback>
      <p v-if="preview.containingFolderError.value" class="file-preview-action-error" role="alert">{{ t('memory.file.openContainingFolderFailed', { error: preview.containingFolderError.value }) }}</p>
    </template>
  </ImageLightbox>
  <MarkdownInteractionDialogs :interaction="markdownInteractions" />
</template>

<style scoped>
.file-preview-backdrop {
  --file-preview-edge: clamp(12px, 1.4vw, 16px);
  --file-preview-top: max(var(--file-preview-edge), calc(env(titlebar-area-height, 0px) + var(--file-preview-edge)));
  position: fixed;
  inset: 0;
  z-index: 1300;
  box-sizing: border-box;
  display: flex;
  justify-content: flex-end;
  padding: var(--file-preview-top) var(--file-preview-edge) var(--file-preview-edge);
  background: var(--ui-dialog-backdrop, #0005);
  backdrop-filter: blur(4px);
}
.file-preview {
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  width: min(860px, 100%);
  height: 100%;
  min-height: 0;
  overflow: hidden;
  color: var(--ui-dialog-text, #e2e8f0);
  background: var(--ui-dialog-background, #0f172a);
  border: 1px solid var(--ui-dialog-border, #475569);
  border-radius: var(--ui-dialog-radius, 14px);
  box-shadow: var(--ui-dialog-shadow);
  outline: none;
}
.file-preview-inline { display: flex; flex: 1; min-width: 0; min-height: 0; }
.file-preview-inline .file-preview { width: 100%; height: 100%; border: 0; border-radius: 0; box-shadow: none; }
.file-preview-editing { display: flex; flex-direction: column; }
.file-preview-markdown-live { display: flex; flex-direction: column; padding: 0; overflow: hidden; }
.file-preview-image { display: flex; }
.file-preview-header {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 14px 18px;
  border-bottom: 1px solid var(--ui-dialog-divider, #334155);
  background: var(--ui-dialog-background, #0f172a);
}
.file-preview-title { display: flex; flex: 1; flex-direction: column; gap: 3px; min-width: 0; }
.file-preview-title strong {
  overflow: hidden;
  font-size: 15px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: -0.01em;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.file-preview-title small {
  overflow: hidden;
  color: var(--text-secondary, var(--ui-muted-text));
  font-size: 12px;
  line-height: 1.35;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.file-preview-actions {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
}
.file-preview-close-wrap { display: inline-flex; align-items: center; }
.file-preview-close-wrap:not(:first-child) {
  margin-inline-start: 2px;
  padding-inline-start: 10px;
  border-inline-start: 1px solid var(--ui-dialog-divider, #334155);
}
.file-preview-action-error { margin: 0; padding: 8px 18px; border-bottom: 1px solid var(--ui-dialog-divider, #334155); overflow-wrap: anywhere; }
.file-preview-action-error.is-save-error { color: var(--ui-danger-text, var(--accent-red)); font-size: 12.5px; }
.file-preview-action,
.file-preview-actions :deep(button:not(.dialog-close-button)) {
  display: inline-flex;
  flex-shrink: 0;
  align-items: center;
  justify-content: center;
  height: 30px;
  padding: 0 11px;
  border: 1px solid var(--border-subtle, var(--ui-dialog-border, #475569));
  border-radius: 8px;
  color: var(--ui-dialog-text, var(--text-primary));
  background: var(--bg-secondary, transparent);
  font: inherit;
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1;
  text-decoration: none;
  white-space: nowrap;
  cursor: pointer;
  transition: border-color 120ms ease, background 120ms ease, color 120ms ease;
}
.file-preview-action:hover:not(:disabled),
.file-preview-actions :deep(button:not(.dialog-close-button):hover:not(:disabled)) {
  border-color: var(--border-light, var(--ui-dialog-border, #64748b));
  background: var(--bg-hover, rgba(148, 163, 184, 0.14));
  color: var(--text-primary, inherit);
}
.file-preview-action:focus-visible,
.file-preview-actions :deep(button:not(.dialog-close-button):focus-visible) {
  outline: 2px solid var(--ui-control-focus, var(--accent-blue));
  outline-offset: 2px;
}
.file-preview-action:disabled,
.file-preview-actions :deep(button:not(.dialog-close-button):disabled) { cursor: wait; opacity: .6; }
.file-preview-media { max-width: 100%; max-height: 100%; }
.file-preview-pdf { width: 100%; height: 100%; min-height: 400px; border: 0; }
.file-preview-body { flex: 1; min-height: 0; overflow: auto; padding: 20px; line-height: 1.7; overflow-wrap: anywhere; }
.file-preview-body.file-preview-markdown-live { padding: 0; overflow: hidden; }
.file-preview-plain-editor {
  flex: 1;
  min-height: 0;
  width: 100%;
  box-sizing: border-box;
  resize: none;
  padding: 12px;
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  background: var(--bg-primary);
  color: var(--text-primary);
  font: inherit;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
pre { margin: 0; white-space: pre-wrap; tab-size: 4; }
.file-preview-line { position: relative; display: block; min-height: 1.7em; padding-inline-start: 7ch; }
.file-preview-line::before { position: absolute; inset-inline-start: 0; width: 5ch; text-align: end; opacity: .6; user-select: none; content: attr(data-line); }
.file-preview-line.is-target { background: #3184d638; box-shadow: inset 3px 0 #3184d6; }
.file-preview-line.is-target::before { opacity: 1; font-weight: bold; }
.file-preview-markdown { max-width: 860px; margin: 0 auto; }
:deep(.file-preview-markdown pre) { overflow: auto; padding: 12px 14px; background: color-mix(in srgb, var(--bg-secondary) 82%, transparent); border: 1px solid var(--border-subtle); border-radius: 8px; white-space: pre; }
:deep(.file-preview-markdown code) { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.9em; }
:deep(.file-preview-markdown :not(pre) > code) { padding: 1px 5px; border-radius: 5px; background: color-mix(in srgb, var(--bg-tertiary) 62%, transparent); }
:deep(.file-preview-markdown blockquote) { margin: 12px 0; padding: 6px 14px; border-left: 3px solid color-mix(in srgb, var(--accent-blue, #3b82f6) 65%, transparent); background: color-mix(in srgb, var(--bg-secondary) 45%, transparent); color: var(--text-secondary); border-radius: 0 6px 6px 0; }
:deep(.file-preview-markdown table) { display: block; max-width: 100%; overflow: auto; border-collapse: collapse; }
:deep(.file-preview-markdown th), :deep(.file-preview-markdown td) { padding: 8px 10px; border: 1px solid var(--ui-dialog-divider, #475569); }
:deep(.file-preview-markdown th) { background: color-mix(in srgb, var(--bg-secondary) 75%, transparent); }
:deep(.file-preview-markdown a) { color: var(--text-accent, var(--accent-blue, #3b82f6)); }
:deep(.file-preview-markdown img) { max-width: 100%; border-radius: 8px; }
:deep(.file-preview-markdown h1) { font-size: 1.7em; padding-bottom: 6px; border-bottom: 1px solid var(--border-subtle); }
:deep(.file-preview-markdown h2) { font-size: 1.38em; padding-bottom: 4px; border-bottom: 1px solid color-mix(in srgb, var(--border-subtle) 65%, transparent); }
@media (prefers-reduced-transparency: reduce) {
  .file-preview-backdrop { backdrop-filter: none; }
}
@media (max-width: 700px) {
  .file-preview-backdrop {
    padding: max(env(safe-area-inset-top, 0px), env(titlebar-area-height, 0px)) 0 0;
  }
  .file-preview {
    width: 100%;
    border: 0;
    border-radius: 0;
  }
}
@media (max-width: 540px) {
  .file-preview-header { flex-direction: column; align-items: stretch; gap: 10px; padding: 12px 14px; }
  .file-preview-actions { flex-wrap: wrap; justify-content: flex-end; }
  .file-preview-close-wrap:not(:first-child) { margin-inline-start: 0; padding-inline-start: 0; border-inline-start: 0; }
}
</style>

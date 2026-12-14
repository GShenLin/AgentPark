<script setup lang="ts">
import { inject } from 'vue'
import type { FileReadContext } from '../api'
import { fileHref } from '../fileHref'
import { t } from '../i18n'
import { memoryFileContextKey } from '../composables/useMemoryFilePreview'
import { useMarkdownInteractions } from '../composables/useMarkdownInteractions'
import MarkdownInteractionDialogs from './MarkdownInteractionDialogs.vue'
import FileOpenLink from './FileOpenLink.vue'

const props = withDefaults(defineProps<{
  part: Record<string, unknown>
  compact?: boolean
  fileContext?: FileReadContext | null
}>(), {
  compact: false,
})

const inherited = inject(memoryFileContextKey, () => null)
const context = () => props.fileContext === undefined ? inherited() : props.fileContext
const interaction = useMarkdownInteractions({ context })

type ResourcePayload = {
  uri: string
  kind: string
  name: string
  mime: string
}

function resourcePayload(part: Record<string, unknown>): ResourcePayload {
  const resource = part && typeof part === 'object' ? (part as any).resource : null
  if (!resource || typeof resource !== 'object') {
    return { uri: '', kind: 'file', name: '', mime: '' }
  }
  return {
    uri: String((resource as any).uri || '').trim(),
    kind: String((resource as any).kind || 'file').trim().toLowerCase() || 'file',
    name: String((resource as any).name || '').trim(),
    mime: String((resource as any).mime || '').trim().toLowerCase(),
  }
}

function resourceExtension(value: string) {
  const q = String(value || '').split('?')[0] || ''
  const path = q.split('#')[0] || ''
  const idx = path.lastIndexOf('.')
  if (idx < 0 || idx === path.length - 1) return ''
  return path.slice(idx + 1).toLowerCase()
}

function resourceLabel(part: Record<string, unknown>) {
  const { kind } = resourcePayload(part)
  return kind === 'file' || kind === 'image' || kind === 'audio' || kind === 'video'
    ? t(`memory.file.kind.${kind}`)
    : kind
}

function resourceDisplayName(part: Record<string, unknown>) {
  const payload = resourcePayload(part)
  if (payload.name) return payload.name
  if (!payload.uri) return ''
  const normalized = payload.uri.replace(/\\/g, '/')
  const chunks = normalized.split('/')
  return chunks[chunks.length - 1] || payload.uri
}

function resourcePreviewHref(part: Record<string, unknown>) {
  const payload = resourcePayload(part)
  return fileHref(payload.uri, context())
}

function resourceCanPreviewImage(part: Record<string, unknown>) {
  const payload = resourcePayload(part)
  const ext = resourceExtension(payload.uri)
  if (payload.kind === 'image') return true
  if (payload.mime.startsWith('image/')) return true
  return ['png', 'jpg', 'jpeg', 'webp', 'gif', 'bmp', 'svg'].includes(ext)
}

function resourceCanPreviewVideo(part: Record<string, unknown>) {
  const payload = resourcePayload(part)
  const ext = resourceExtension(payload.uri)
  if (payload.kind === 'video') return true
  if (payload.mime.startsWith('video/')) return true
  return ['mp4', 'mov', 'mkv', 'webm', 'avi', 'flv'].includes(ext)
}

function resourceCanPreviewAudio(part: Record<string, unknown>) {
  const payload = resourcePayload(part)
  const ext = resourceExtension(payload.uri)
  if (payload.kind === 'audio') return true
  if (payload.mime.startsWith('audio/')) return true
  return ['mp3', 'wav', 'ogg', 'flac', 'm4a'].includes(ext)
}
</script>

<template>
  <div class="feed-resource" :class="{ 'feed-resource-compact': compact }">
    <div v-if="!compact" class="feed-resource-head">
      <span class="feed-resource-kind">{{ resourceLabel(part) }}</span>
      <span v-if="resourceDisplayName(part)" class="feed-resource-name">{{ resourceDisplayName(part) }}</span>
    </div>
    <img
      v-if="resourceCanPreviewImage(part) && resourcePreviewHref(part)"
      class="feed-resource-image"
      :src="resourcePreviewHref(part)"
      :alt="resourceDisplayName(part) || resourceLabel(part)"
      loading="lazy"
      @click.stop="interaction.handleClick"
    />
    <video
      v-else-if="resourceCanPreviewVideo(part) && resourcePreviewHref(part)"
      class="feed-resource-video"
      controls
      preload="metadata"
      :src="resourcePreviewHref(part)"
    ></video>
    <audio
      v-else-if="resourceCanPreviewAudio(part) && resourcePreviewHref(part)"
      class="feed-resource-audio"
      controls
      preload="metadata"
      :src="resourcePreviewHref(part)"
    ></audio>
    <div v-if="!compact" class="feed-resource-actions">
      <FileOpenLink
        v-if="resourcePreviewHref(part)"
        class="feed-resource-link"
        :href="resourcePayload(part).uri"
        :context="context()"
        target="_blank"
        rel="noreferrer"
      >{{ t('memory.file.open') }}</FileOpenLink>
      <FileOpenLink
        v-if="resourcePayload(part).uri"
        class="feed-resource-link"
        :href="resourcePayload(part).uri"
        :context="context()"
        download
        target="_blank"
        rel="noreferrer"
      >{{ t('memory.file.download') }}</FileOpenLink>
    </div>
    <div v-if="!compact" class="feed-resource-uri">{{ resourcePayload(part).uri }}</div>
    <MarkdownInteractionDialogs :interaction="interaction" />
  </div>
</template>

<style scoped>
.feed-resource {
  display: flex;
  flex-direction: column;
  gap: 8px;
  border-radius: 8px;
  padding: 8px;
  border: 1px solid var(--border-light);
  background: var(--bg-secondary);
}

.feed-resource-head {
  display: flex;
  align-items: baseline;
  gap: 8px;
  min-width: 0;
  flex-wrap: wrap;
}

.feed-resource-kind {
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.4px;
  color: var(--text-secondary);
}

.feed-resource-name {
  font-size: 12px;
  color: var(--text-primary);
  word-break: break-word;
}

.feed-resource-image {
  width: auto;
  max-width: min(240px, 100%);
  max-height: 180px;
  object-fit: contain;
  border-radius: 8px;
  border: 1px solid var(--border-light);
  background: rgba(0, 0, 0, 0.2);
  cursor: zoom-in;
}

.feed-resource-compact {
  min-height: 0;
  height: 100%;
  padding: 4px;
  background-color: var(--bg-secondary);
  background-image:
    linear-gradient(45deg, rgba(148, 163, 184, 0.14) 25%, transparent 25%),
    linear-gradient(-45deg, rgba(148, 163, 184, 0.14) 25%, transparent 25%),
    linear-gradient(45deg, transparent 75%, rgba(148, 163, 184, 0.14) 75%),
    linear-gradient(-45deg, transparent 75%, rgba(148, 163, 184, 0.14) 75%);
  background-position: 0 0, 0 6px, 6px -6px, -6px 0;
  background-size: 12px 12px;
}

.feed-resource-compact .feed-resource-image {
  width: 100%;
  max-width: 100%;
  height: 100%;
  max-height: 100%;
  border: 0;
}

.feed-resource-video {
  width: 100%;
  max-width: 420px;
  max-height: 300px;
  border-radius: 8px;
  border: 1px solid var(--border-light);
  background: #000;
}

.feed-resource-audio {
  width: 100%;
  max-width: 420px;
}

.feed-resource-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.feed-resource-link {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid rgba(56, 189, 248, 0.45);
  background: rgba(14, 116, 144, 0.2);
  color: rgba(186, 230, 253, 0.98);
  text-decoration: none;
  font-size: 11px;
}

.feed-resource-uri {
  font-size: 12px;
  color: var(--text-secondary);
  word-break: break-all;
}
</style>

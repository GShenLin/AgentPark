import { computed, inject, nextTick, onScopeDispose, ref } from 'vue'
import type { FileReadContext, MessageEnvelope } from '../api'
import type { ParsedFilePatch } from '../utils/responseMetadataDiff'
import { collectMessageFilePatches, documentFilePath, localFileLinkFromAnchor, matchingFilePatches, type SourceLocation } from '../components/memoryFileLinks'
import { handleMarkdownCodeCopyClick } from '../components/markdownCodeCopy'
import { memoryFileContextKey, memoryFilePreviewKey } from './useMemoryFilePreview'

type MetadataAccess = { deferred: boolean; load?: () => Promise<void> }
type MarkdownInteractionOptions = {
  message?: () => MessageEnvelope
  metadata?: () => MetadataAccess
  openFile?: (path: string, location?: SourceLocation) => void | Promise<void>
  documentPath?: () => string | undefined
  context?: () => FileReadContext | null
  openLinkedImageAsFile?: boolean
}

/** Shared interaction policy for conversation Markdown in every host and layout. */
export function useMarkdownInteractions(options: MarkdownInteractionOptions = {}) {
  const previewFile = inject(memoryFilePreviewKey, null)
  const inheritedContext = inject(memoryFileContextKey, () => null)
  const fileContext = options.context || inheritedContext
  const patches = computed(() => options.message ? collectMessageFilePatches(options.message()) : [])
  const diffPath = ref('')
  const diffPatches = ref<ParsedFilePatch[]>([])
  const previewImage = ref({ src: '', alt: '' })
  let requestId = 0
  onScopeDispose(() => { requestId++ })

  function closeDiff() {
    diffPath.value = ''
    diffPatches.value = []
  }

  function showDiff(path: string) {
    const matching = matchingFilePatches(path, patches.value)
    if (!matching.length) return false
    diffPath.value = path
    diffPatches.value = matching
    return true
  }

  async function openFile(path: string, location?: SourceLocation) {
    const document = options.documentPath?.()
    if (document) path = documentFilePath(path, document)
    const id = ++requestId
    closeDiff()
    // 显式行号指向当前文件，差异视图不一定包含该行。
    if (!location && showDiff(path)) return
    const metadata = location ? undefined : options.metadata?.()
    if (metadata?.deferred) {
      if (!metadata.load) throw new Error('File change metadata is not available yet.')
      await metadata.load()
      await nextTick()
      if (id !== requestId) return
      if (options.metadata?.().deferred) throw new Error('Failed to load file change metadata. Please try again.')
      if (showDiff(path)) return
    }
    if (options.openFile) await options.openFile(path, location)
    else if (previewFile) await previewFile(path, options.context?.(), location)
    else throw new Error('无法预览文件：当前会话未提供文件预览上下文。')
  }

  async function handleClick(event: MouseEvent) {
    // Copy handling cancels its own event synchronously. Never await it before
    // intercepting a link: native navigation can run as soon as dispatch returns.
    void handleMarkdownCodeCopyClick(event)
    if (event.defaultPrevented) return
    const target = event.target as HTMLElement | null
    const image = target?.closest('img') as HTMLImageElement | null
    if (image && !options.openLinkedImageAsFile) {
      event.preventDefault()
      previewImage.value = { src: image.currentSrc || image.src, alt: image.alt }
      return
    }
    const anchor = target?.closest('a') as HTMLAnchorElement | null
    if (!anchor) return
    try {
      const file = localFileLinkFromAnchor(anchor)
      if (!file) return
      event.preventDefault()
      await openFile(file.path, file.location)
    } catch (error) {
      window.alert(String((error as Error)?.message || error))
    }
  }

  return { handleClick, diffPath, diffPatches, closeDiff, previewImage, fileContext }
}

export type MarkdownInteractions = ReturnType<typeof useMarkdownInteractions>

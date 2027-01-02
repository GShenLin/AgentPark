import { computed, onBeforeUnmount, ref, watch, type Ref } from 'vue'
import { resolveDroppedPaths } from './droppedPaths'
import { uploadFiles } from '../uploadApi'
import { hasBoardClipboardMarker } from '../components/agent-board/boardClipboardProtocol'
import { readFileReferenceDragData } from '../components/workspaceFileViewer'
import { fileMentionText } from '../fileMentions'
import type { MessageAttachment } from './messageAttachments'
import { composerTextInput } from './composerTextInput'
import { MESSAGE_CLIPBOARD_TYPE, readClipboardMessage } from '../messageClipboard'

export function useMessageAttachments(options: {
  text: Ref<string>; attachments: Ref<MessageAttachment[]>; context: () => string
  onError: (message: string) => void
}) {
  const uploads = ref(0)
  let generation = 0
  watch(options.context, () => { generation++; uploads.value = 0 }, { flush: 'sync' })
  onBeforeUnmount(() => { generation++ })

  function appendAttachments(files: MessageAttachment[]) {
    for (const file of files) {
      if (!options.attachments.value.some(item => item.path === file.path)) options.attachments.value.push(file)
    }
  }

  async function receive(work: () => Promise<MessageAttachment[]>) {
    const captured = generation
    uploads.value++
    try {
      const files = await work()
      if (captured !== generation) return
      appendAttachments(files)
    } catch (error) {
      if (captured === generation) options.onError(error instanceof Error ? error.message : String(error))
    } finally { if (captured === generation) uploads.value-- }
  }

  function insertFileReference(path: string, target: EventTarget | null = null) {
    const safePath = String(path || '').trim()
    if (!safePath) return
    const snippet = fileMentionText(safePath)
    const input = composerTextInput(target)
    if (input) {
      input.focus()
      const start = input.selectionStart
      const end = input.selectionEnd
      const needsSpace = start > 0 && !/\s/.test(input.value[start - 1] ?? '')
      const insertion = (needsSpace ? ' ' : '') + snippet
      input.replaceRange(insertion, start, end)
      input.setSelectionRange(start + insertion.length, start + insertion.length)
      return
    }
    const current = options.text.value
    const needsSpace = current.length > 0 && !/\s$/.test(current)
    options.text.value = current + (needsSpace ? ' ' : '') + snippet
  }

  function addFiles(files: File[]) {
    return receive(async () => (await uploadFiles(files, 'message-composer')).files)
  }
  function drop(event: DragEvent) {
    event.preventDefault(); event.stopPropagation()
    const fileReference = readFileReferenceDragData(event.dataTransfer)
    if (fileReference) {
      insertFileReference(fileReference.path, event.target)
      return Promise.resolve()
    }
    return receive(() => resolveDroppedPaths(event, 'message-composer-drop'))
  }
  function insertText(text: string, target: EventTarget | null) {
    if (!text) return
    const input = composerTextInput(target)
    const current = options.text.value
    const start = input?.selectionStart ?? current.length
    const end = input?.selectionEnd ?? start
    options.text.value = current.slice(0, start) + text + current.slice(end)
    if (input) requestAnimationFrame(() => input.setSelectionRange(start + text.length, start + text.length))
  }

  function paste(event: ClipboardEvent) {
    const data = event.clipboardData
    if (data && Array.from(data.types).includes(MESSAGE_CLIPBOARD_TYPE)) {
      event.preventDefault()
      try {
        const message = readClipboardMessage(data)
        insertText(message.text, event.target)
        appendAttachments(message.attachments)
      } catch (error) {
        options.onError(error instanceof Error ? error.message : String(error))
      }
      return
    }
    if (hasBoardClipboardMarker(data)) {
      event.preventDefault()
      options.onError('请将复制的智能体粘贴到看板画布。')
      return
    }
    const items = Array.from(data?.items || []).filter(item => item.kind === 'file')
    const files = items.length ? items.map(item => item.getAsFile()) : Array.from(data?.files || [])
    if (!files.length) return
    event.preventDefault()
    if (files.some(file => !file)) { options.onError('无法读取剪贴板中的文件，请重新复制。'); return }
    insertText(data?.getData('text/plain') || '', event.target)
    return addFiles(files as File[])
  }
  return { isUploading: computed(() => uploads.value > 0), addFiles, drop, paste, insertFileReference,
    remove: (index: number) => options.attachments.value.splice(index, 1) }
}

import { CHAT_FILE_CHUNK, MAX_CHAT_FILES, type deviceChatApi } from '../../deviceChatApi'

export function appendChatFiles(current: File[], added: File[]): File[] {
  const files = [...current, ...added]
  if (files.length > MAX_CHAT_FILES) throw new Error(`每条消息最多发送 ${MAX_CHAT_FILES} 个附件。`)
  return files
}

export async function uploadChatFiles(api: ReturnType<typeof deviceChatApi>, room: string, id: string,
  files: File[], signal: AbortSignal, progress: (bytes: number) => void) {
  if (!files.length) return
  let { offsets } = await api.offer(room, id, files.map(({ name, size }) => ({ name, size })), signal)
  if (offsets.length !== files.length || files.some((file, i) => {
    const offset = offsets[i]
    return offset === undefined || !Number.isSafeInteger(offset) || offset < 0 ||
      offset > file.size || (offset !== file.size && offset % CHAT_FILE_CHUNK !== 0)
  })) {
    throw new Error('后端返回了无效的附件进度。')
  }
  const report = () => progress(offsets.reduce((sum, offset) => sum + offset, 0))
  report()
  for (const [position, file] of files.entries()) {
    while (true) {
      const offset = offsets[position]
      if (offset === undefined) throw new Error('后端缺少附件进度。')
      if (offset === file.size) break
      if (signal.aborted) throw new DOMException('Attachment upload cancelled', 'AbortError')
      const end = Math.min(file.size, offset + CHAT_FILE_CHUNK)
      const result = await api.chunk(room, id, position, offset, file.slice(offset, end), signal)
      if (result.offsets.length !== offsets.length || result.offsets.some((value, index) =>
        value !== (index === position ? end : offsets[index]))) {
        throw new Error('后端未确认写入完整的附件分块。')
      }
      offsets = result.offsets
      report()
    }
  }
}

export function chatFileSize(bytes: number): string {
  return bytes >= 1_000_000 ? `${(bytes / 1_000_000).toFixed(2)} MB`
    : bytes >= 1_000 ? `${(bytes / 1_000).toFixed(1)} KB` : `${bytes} B`
}

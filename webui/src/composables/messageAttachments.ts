import type { FileReadContext, MessageEnvelope, ResourceKind } from '../api'
import { fileHref } from '../fileHref'

export type MessageAttachment = { name: string; path: string; kind?: string; mime?: string }
export type MessageResource = { uri: string; name: string; kind: ResourceKind; mime: string; source: string }

export function attachmentResource(file: MessageAttachment, source: string): MessageResource {
  const declared = file.kind as ResourceKind
  let kind: ResourceKind = 'file'
  if (['image', 'video', 'audio', 'doc', 'file', 'url'].includes(declared)) kind = declared
  else if (file.mime?.startsWith('image/') || /\.(png|jpg|jpeg|webp|gif|bmp|svg)$/i.test(file.path)) kind = 'image'
  else if (file.mime?.startsWith('audio/') || /\.(mp3|wav|ogg|flac|m4a)$/i.test(file.path)) kind = 'audio'
  else if (file.mime?.startsWith('video/') || /\.(mp4|mov|mkv|webm|avi|flv|m4v)$/i.test(file.path)) kind = 'video'
  else if (/\.(pdf|docx?|pptx?|xlsx?|txt|md)$/i.test(file.path)) kind = 'doc'
  return { uri: file.path, name: file.name, kind, mime: file.mime || '', source }
}

export function composeMessage(text: string, attachments: MessageAttachment[], source: string): string | MessageEnvelope {
  const trimmed = text.trim()
  if (!attachments.length && trimmed) return trimmed
  return { role: 'user', parts: [
    ...(trimmed ? [{ type: 'text' as const, text: trimmed }] : []),
    ...attachments.map(file => ({ type: 'resource' as const, resource: attachmentResource(file, source) })),
  ] }
}

export function isImageAttachment(file: MessageAttachment) {
  return attachmentResource(file, '').kind === 'image'
}

export function attachmentPreviewHref(file: MessageAttachment, context?: FileReadContext | null) {
  return fileHref(file.path, context)
}

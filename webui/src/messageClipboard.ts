import { getActiveApiBase } from './api/http'
import { copyText } from './clipboard'
import type { MessageAttachment } from './composables/messageAttachments'
import { isRemoteBoard } from './portal/environment'

export type ClipboardMessage = { text: string; attachments: MessageAttachment[] }
export const MESSAGE_CLIPBOARD_TYPE = 'application/x-agentpark-message'

// File references belong to the backend that owns the original message.
function resourceScope() {
  const { origin, pathname } = window.location
  return isRemoteBoard() ? origin + pathname : getActiveApiBase() || origin
}

export async function writeClipboardMessage(message: ClipboardMessage) {
  if (!message.attachments.length) {
    if (!message.text.trim()) throw new Error('No message content to copy.')
    return copyText(message.text)
  }
  const payload = JSON.stringify({ version: 1, scope: resourceScope(), attachments: message.attachments })
  let written = false
  const onCopy = (event: ClipboardEvent) => {
    event.preventDefault()
    event.stopImmediatePropagation()
    if (!event.clipboardData) return
    event.clipboardData.setData('text/plain', message.text)
    event.clipboardData.setData(MESSAGE_CLIPBOARD_TYPE, payload)
    written = true
  }
  document.addEventListener('copy', onCopy, true)
  try {
    if (!document.execCommand('copy') || !written) throw new Error('Clipboard did not accept the message attachments.')
  } finally {
    document.removeEventListener('copy', onCopy, true)
  }
}

function isAttachment(value: unknown): value is MessageAttachment {
  return typeof value === 'object' && value !== null &&
    'path' in value && typeof value.path === 'string' && !!value.path.trim() &&
    'name' in value && typeof value.name === 'string' &&
    (!('kind' in value) || typeof value.kind === 'string') &&
    (!('mime' in value) || typeof value.mime === 'string')
}

export function readClipboardMessage(data: DataTransfer): ClipboardMessage {
  const payload = JSON.parse(data.getData(MESSAGE_CLIPBOARD_TYPE))
  if (payload?.version !== 1 || !Array.isArray(payload.attachments) ||
      !payload.attachments.length || !payload.attachments.every(isAttachment)) {
    throw new Error('剪贴板中的消息附件格式无效，请重新复制。')
  }
  if (payload.scope !== resourceScope()) throw new Error('附件来自其他设备或服务，请在原设备粘贴或手动上传文件。')
  return { text: data.getData('text/plain'), attachments: payload.attachments }
}

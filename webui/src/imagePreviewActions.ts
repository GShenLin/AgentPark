import { t } from './i18n'

type ImageSaveFile = {
  createWritable(): Promise<WritableStream<Uint8Array>>
}
type ImageSavePicker = (options: { suggestedName: string }) => Promise<ImageSaveFile>

async function imageBlob(src: string, signal?: AbortSignal): Promise<Blob> {
  const response = await fetch(src, { signal })
  if (!response.ok) throw new Error(`HTTP ${response.status}`)
  const blob = await response.blob()
  if (!blob.size) throw new Error('Empty image')
  return blob
}

async function pngBlob(src: string, signal?: AbortSignal): Promise<Blob> {
  const blob = await imageBlob(src, signal)
  if (blob.type === 'image/png') return blob
  const url = URL.createObjectURL(blob)
  try {
    const image = new Image()
    image.src = url
    await image.decode()
    signal?.throwIfAborted()
    const canvas = document.createElement('canvas')
    canvas.width = image.naturalWidth
    canvas.height = image.naturalHeight
    const context = canvas.getContext('2d')
    if (!context) throw new Error('Image conversion unavailable')
    context.drawImage(image, 0, 0)
    return await new Promise<Blob>((resolve, reject) => canvas.toBlob(
      result => result ? resolve(result) : reject(new Error('Image conversion failed')), 'image/png',
    ))
  } finally {
    URL.revokeObjectURL(url)
  }
}

export async function copyPreviewImage(src: string, signal?: AbortSignal): Promise<void> {
  if (!navigator.clipboard?.write || typeof ClipboardItem === 'undefined') throw new Error(t('image.copyUnsupported'))
  const png = pngBlob(src, signal)
  // Pass a promise to ClipboardItem so the clipboard request retains the menu click's user gesture.
  await Promise.all([navigator.clipboard.write([new ClipboardItem({ 'image/png': png })]), png])
}

export function previewImageName(src: string, fileName?: string, type = ''): string {
  const url = new URL(src, window.location.href)
  const path = fileName || url.searchParams.get('path') ||
    (url.protocol === 'data:' || url.protocol === 'blob:' ? 'image' : decodeURIComponent(url.pathname))
  const name = path.split(/[\\/]/).pop()?.replace(/[<>:"/\\|?*\u0000-\u001f]/g, '_').trim() || 'image'
  if (/\.(?:png|jpe?g|gif|webp|avif|bmp|svg|ico|tiff?)$/i.test(name)) return name
  const extensions: Record<string, string> = {
    'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif', 'image/webp': 'webp',
    'image/avif': 'avif', 'image/bmp': 'bmp', 'image/svg+xml': 'svg', 'image/tiff': 'tiff',
    'image/x-icon': 'ico', 'image/vnd.microsoft.icon': 'ico',
  }
  return `${name}.${extensions[type] || 'png'}`
}

export async function savePreviewImage(src: string, fileName?: string, signal?: AbortSignal): Promise<void> {
  const picker = (window as Window & { showSaveFilePicker?: ImageSavePicker }).showSaveFilePicker
  // Show the picker before awaiting a network read, while the user gesture is still active.
  const destination = picker ? await picker.call(window, { suggestedName: previewImageName(src, fileName) }) : null
  let writable: WritableStreamDefaultWriter<Uint8Array> | undefined
  try {
    const blob = await imageBlob(src, signal)
    signal?.throwIfAborted()
    if (destination) {
      writable = (await destination.createWritable()).getWriter()
      await writable.write(new Uint8Array(await blob.arrayBuffer()))
      signal?.throwIfAborted()
      await writable.close()
      return
    }
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = previewImageName(src, fileName, blob.type)
    document.body.appendChild(anchor)
    try { anchor.click() } finally {
      anchor.remove()
      // Allow the browser to start consuming the download before releasing its object URL.
      window.setTimeout(() => URL.revokeObjectURL(url), 60_000)
    }
  } catch (error) {
    if (writable) await writable.abort(error)
    throw error
  } finally {
    writable?.releaseLock()
  }
}

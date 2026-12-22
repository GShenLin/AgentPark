<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { onScopeDispose, ref } from 'vue'
import { isRemoteBoard } from '../../portal/environment'
import ActionButton from '../ActionButton.vue'
import ImageLightbox from '../ImageLightbox.vue'
import type { ChatAttachment } from '../../deviceChatApi'
import { chatFileSize } from './deviceChatFiles'

const props = defineProps<{ file: ChatAttachment; previewUrl: string | null; downloadUrl: string }>()
const previewFailed = ref(false)
const previewOpen = ref(false)
const useBrowser = typeof navigator !== 'undefined' && /\bAgentParkAndroid\//.test(navigator.userAgent)
const cloudBoard = isRemoteBoard()
const error = ref('')
const downloaded = ref(0)
const download = ref<AbortController | null>(null)
type SavePicker = (options: { suggestedName: string }) => Promise<{ createWritable(): Promise<WritableStream<Uint8Array>> }>

async function saveCloudFile() {
  if (download.value) return
  error.value = ''
  const savePicker = (window as Window & { showSaveFilePicker?: SavePicker }).showSaveFilePicker
  if (!savePicker) {
    error.value = '此浏览器不支持直接保存云端画板附件。请使用支持文件保存的浏览器，或在设备本机下载。'
    return
  }
  const controller = new AbortController()
  download.value = controller
  downloaded.value = 0
  try {
    const file = await savePicker.call(window, { suggestedName: props.file.name })
    controller.signal.throwIfAborted()
    const response = await fetch(props.downloadUrl, { signal: controller.signal })
    if (!response.ok || !response.body || !response.headers.get('content-disposition')?.startsWith('attachment;')) {
      throw new Error('无法从当前设备下载附件。')
    }
    const counted = new TransformStream<Uint8Array, Uint8Array>({
      transform(chunk, destination) {
        downloaded.value += chunk.byteLength
        if (downloaded.value > props.file.size) throw new Error('附件超过了声明的大小。')
        destination.enqueue(chunk)
      },
      flush() {
        if (downloaded.value !== props.file.size) throw new Error('附件下载不完整。')
      },
    })
    await response.body.pipeThrough(counted).pipeTo(await file.createWritable(), { signal: controller.signal })
  } catch (e) {
    if (!(e instanceof DOMException && e.name === 'AbortError')) error.value = String((e as Error).message || e)
    controller.abort()
  } finally {
    download.value = null
  }
}

onScopeDispose(() => download.value?.abort())
</script>

<template>
  <div class="chat-attachment">
    <button v-if="previewUrl && !previewFailed" type="button" class="chat-attachment-preview" :data-chat-image-position="file.position"
      :aria-label="`查看大图 ${file.name}`" aria-haspopup="dialog" @click="previewOpen = true">
      <img :src="previewUrl" :alt="file.name" loading="lazy" @error="previewFailed = true" />
    </button>
    <ImageLightbox v-if="previewOpen && previewUrl" open :src="previewUrl" :alt="file.name" :file-name="file.name" @close="previewOpen = false" />
    <small v-if="previewFailed">无法预览图片，可以下载原文件。</small>
    <small v-if="useBrowser">{{ file.name }} · {{ chatFileSize(file.size) }} — 请用支持文件保存的桌面浏览器打开设备互联，或在设备本机下载。</small>
    <template v-else-if="cloudBoard">
      <ActionButton compact :disabled="!!download" @click="saveCloudFile">下载 {{ file.name }} · {{ chatFileSize(file.size) }}</ActionButton>
      <template v-if="download">
        <progress v-if="file.size" :value="downloaded" :max="file.size" aria-label="附件下载进度" />
        <ActionButton compact @click="download.abort()">取消下载</ActionButton>
      </template>
    </template>
    <a v-else :href="downloadUrl" download>下载 {{ file.name }} · {{ chatFileSize(file.size) }}</a>
    <small v-if="error" role="alert">{{ appErrorMessage(error) }}</small>
  </div>
</template>

<style scoped>
.chat-attachment { display: grid; justify-items: start; gap: 4px; margin-top: 6px; min-width: 0; overflow-wrap: anywhere; }
.chat-attachment-preview {
  display: block; max-width: min(100%, 360px); min-width: 0; min-height: 0;
  padding: 0; border: 0; border-radius: 8px; background: transparent; cursor: zoom-in;
}
.chat-attachment-preview:focus-visible { outline: 2px solid var(--ui-control-focus); outline-offset: 2px; }
.chat-attachment-preview img { display: block; max-width: 100%; max-height: 280px; object-fit: contain; border-radius: inherit; }
</style>

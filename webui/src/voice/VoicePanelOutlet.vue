<script setup lang="ts">
import { inject, onBeforeUnmount, onMounted, ref } from 'vue'
import { workspaceVoiceKey } from './workspaceVoice'

const props = defineProps<{ conversation?: boolean }>()
const voice = inject(workspaceVoiceKey, null)
const outlet = ref<HTMLElement>()

onMounted(() => {
  if (!voice || !outlet.value) return
  // A foreground conversation must win even if it mounted before its workspace.
  if (props.conversation) voice.outlets.push(outlet.value)
  else voice.outlets.unshift(outlet.value)
})

onBeforeUnmount(() => {
  if (!voice || !outlet.value) return
  const index = voice.outlets.indexOf(outlet.value)
  if (index >= 0) voice.outlets.splice(index, 1)
})
</script>

<template>
  <div ref="outlet" class="voice-panel-outlet" />
</template>

<style scoped>
.voice-panel-outlet { display: contents; }
</style>

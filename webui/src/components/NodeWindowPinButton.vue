<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import type { NodeWindowBridge } from '../nodeWindow'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'

const props = defineProps<{ host: Pick<NodeWindowBridge, 'getAlwaysOnTop' | 'setAlwaysOnTop'> }>()
const emit = defineEmits<{ error: [error: unknown] }>()
const pinned = ref(false)
const busy = ref(true)
const available = ref(false)
const label = computed(() => t(pinned.value ? 'nodeUi.unpinWindow' : 'nodeUi.pinWindow'))

onMounted(async () => {
  try {
    pinned.value = await props.host.getAlwaysOnTop()
    available.value = true
  } catch (error) { emit('error', error) }
  finally { busy.value = false }
})

async function toggle() {
  if (busy.value || !available.value) return
  busy.value = true
  try { pinned.value = await props.host.setAlwaysOnTop(!pinned.value) }
  catch (error) { emit('error', error) }
  finally { busy.value = false }
}
</script>

<template>
  <ActionButton icon compact class="node-window-pin" :variant="pinned ? 'primary' : 'default'"
    :disabled="busy || !available" :aria-pressed="pinned" :aria-label="label" :title="label"
    @pointerdown.stop @click.stop="toggle">
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M8 3h8l-1 7 3 3v2H6v-2l3-3-1-7Z" :fill="pinned ? 'currentColor' : 'none'" />
      <path d="M12 15v6" />
    </svg>
  </ActionButton>
</template>

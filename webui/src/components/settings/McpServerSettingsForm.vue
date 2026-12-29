<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import SelectionButton from '../SelectionButton.vue'
import McpRuntimeStatusPanel from './McpRuntimeStatusPanel.vue'

const props = defineProps<{ data: Record<string, unknown> }>()
const emit = defineEmits<{ 'update:data': [value: Record<string, unknown>] }>()

const selectedMcpName = ref('')
const newMcpName = ref('')

const mcpServers = computed<Record<string, Record<string, unknown>>>(() => {
  const value = props.data.mcpServers
  return value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, Record<string, unknown>>
    : {}
})

const mcpNames = computed(() => Object.keys(mcpServers.value))
const selectedMcp = computed(() => mcpServers.value[selectedMcpName.value] || null)
const canAdd = computed(() => {
  const name = newMcpName.value.trim()
  return !!name && !Object.prototype.hasOwnProperty.call(mcpServers.value, name)
})

watch(
  mcpNames,
  (names) => {
    if (!names.includes(selectedMcpName.value)) {
      selectedMcpName.value = names[0] || ''
    }
  },
  { immediate: true },
)

function mcpFieldText(key: string) {
  const value = selectedMcp.value?.[key]
  return value === null || value === undefined ? '' : String(value)
}

function setMcpField(key: string, value: unknown) {
  const name = selectedMcpName.value
  if (!name || !selectedMcp.value) return
  const server = { ...selectedMcp.value }
  if (value === '' || value === null || value === undefined) {
    delete server[key]
  } else {
    server[key] = value
  }
  emit('update:data', { mcpServers: { ...mcpServers.value, [name]: server } })
}

function setMcpNumber(key: string, value: string) {
  const text = String(value || '').trim()
  setMcpField(key, text ? Number(text) : '')
}

function addMcpServer() {
  if (!canAdd.value) return
  const name = newMcpName.value.trim()
  emit('update:data', {
    mcpServers: { ...mcpServers.value, [name]: { label: name, transport: 'streamable-http', url: '' } },
  })
  selectedMcpName.value = name
  newMcpName.value = ''
}

function deleteMcpServer() {
  const name = selectedMcpName.value
  if (!name) return
  const servers = { ...mcpServers.value }
  delete servers[name]
  emit('update:data', { mcpServers: servers })
  selectedMcpName.value = Object.keys(servers)[0] || ''
}
</script>

<template>
  <section class="settings-group mcp-group">
    <div class="mcp-header">
      <p class="mcp-help">{{ t('mcpSettings.description') }}</p>
      <div class="mcp-add">
        <FormTextInput v-model="newMcpName" :aria-label="t('mcpSettings.newServer')"
          :placeholder="t('mcpSettings.newServer')" @keydown.enter.prevent="addMcpServer" />
        <ActionButton :disabled="!canAdd" @click="addMcpServer">{{ t('common.add') }}</ActionButton>
      </div>
    </div>

    <div v-if="mcpNames.length" class="mcp-layout">
      <label class="mcp-selector">
        <span>{{ t('mcpSettings.title') }}</span>
        <FormSelect v-model="selectedMcpName">
          <option v-for="name in mcpNames" :key="name" :value="name">{{ name }}</option>
        </FormSelect>
      </label>
      <nav class="mcp-list" :aria-label="t('mcpSettings.title')">
        <SelectionButton
          v-for="name in mcpNames"
          :key="name"
          class="mcp-item"
          stacked
          :active="selectedMcpName === name"
          :title="name"
          @click="selectedMcpName = name"
        >
          {{ name }}
          <template v-if="mcpServers[name]?.url || mcpServers[name]?.transport" #detail>
            {{ mcpServers[name]?.url || mcpServers[name]?.transport }}
          </template>
        </SelectionButton>
      </nav>

      <div v-if="selectedMcp" class="mcp-fields">
        <div class="mcp-fields-header">
          <h3>{{ selectedMcpName }}</h3>
          <DangerButton compact @click="deleteMcpServer">{{ t('common.delete') }}</DangerButton>
        </div>
        <div class="form-grid">
          <label>
            <span>{{ t('mcpSettings.label') }}</span>
            <FormTextInput :model-value="mcpFieldText('label')" @update:model-value="setMcpField('label', $event)" />
          </label>
          <label>
            <span>{{ t('mcpSettings.transport') }}</span>
            <FormSelect :model-value="mcpFieldText('transport')" @change="setMcpField('transport', $event)">
              <option value="">{{ t('defaults.unset') }}</option>
              <option value="streamable-http">streamable-http</option>
              <option value="stdio">stdio</option>
            </FormSelect>
          </label>
          <label>
            <span>{{ t('mcpSettings.url') }}</span>
            <FormTextInput :model-value="mcpFieldText('url')" @update:model-value="setMcpField('url', $event)" />
          </label>
          <label>
            <span>{{ t('mcpSettings.readTimeout') }}</span>
            <FormTextInput :model-value="mcpFieldText('readTimeoutSeconds')" type="number" min="1" @update:model-value="setMcpNumber('readTimeoutSeconds', $event)" />
          </label>
        </div>
      </div>
    </div>
    <p v-else class="mcp-empty">{{ t('mcpSettings.empty') }}</p>
    <McpRuntimeStatusPanel />
  </section>
</template>

<style scoped src="./McpServerSettingsForm.css"></style>

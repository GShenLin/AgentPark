<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { onUnmounted, ref } from 'vue'
import { getGatewayEgressStatus, type GatewayEgressStatus } from '../../gatewayApi'
import { useVisibleInterval } from '../../utils/visibleInterval'
import ActionButton from '../ActionButton.vue'

const snapshot = ref<GatewayEgressStatus>()
const error = ref('')
const loading = ref(false)
const controller = new AbortController()
const outcomes: Record<string, string> = {
  pending: '等待路由', connecting: '连接备用设备', forwarding: '转发中', completed: '代发成功',
  no_peer: '暂无可用设备', not_configured: '暂无可用设备', unavailable: '备用出口不可用',
  unsupported_destination: '上游不符合路由条件', already_attempted: '本次已尝试过备用出口',
  unsupported_transport: '当前传输协议不支持备用路由',
  output_started: '请求已开始输出或执行', upstream_overloaded: '备用出口也遇到过载',
  connection_failed: '备用出口连接失败',
  timeout_upload: '出口上传停滞', timeout_first_byte: '上传后等待首包超时',
  timeout_stream_idle: '备用出口响应中断',
  delivery_unknown: '转发中断，送达结果未知', cancelled: '已取消', failed: '转发失败', interrupted: '实例重启，结果未知',
}
const triggerLabels: Record<string, string> = {
  curl_5: '代理地址解析失败', curl_6: '上游地址解析失败', curl_7: '连接失败',
  curl_35: 'TLS 握手失败', curl_97: '代理握手失败',
  curl_28: '请求超时', timeout_first_byte: '首包超时',
  timeout_upload: '上传停滞',
  timeout_stream_idle: '流式响应空闲超时', timeout_request: '请求总超时',
}
const loadLabels = { disabled: '转发未启用', offline: '设备未连接', unavailable: '负载不可用' }
const connectionLabels: Record<string, string> = {
  online: '在线', connected: '已连接', connecting: '连接中', new: '协商中', disconnected: '未连接', closed: '已断开', failed: '连接失败',
}

async function refresh() {
  if (controller.signal.aborted || loading.value) return
  loading.value = true
  try {
    snapshot.value = await getGatewayEgressStatus(controller.signal)
    error.value = ''
  } catch (cause) {
    if (!controller.signal.aborted) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    loading.value = false
  }
}

useVisibleInterval(() => { void refresh() }, 5000, { immediate: true })
onUnmounted(() => { controller.abort() })
</script>

<template>
  <section class="gateway-card gateway-egress">
    <header>
      <h3>{{ t('settingsContent.gateway.egress.title') }}</h3>
      <ActionButton compact :disabled="loading" @click="refresh">{{ t('common.refresh') }}</ActionButton>
    </header>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
    <p v-if="loading && !snapshot" role="status">{{ t('settingsContent.gateway.egress.loading') }}</p>
    <template v-if="snapshot">
      <div class="table-wrap">
        <table>
          <thead><tr><th>{{ t('settingsContent.device') }}</th><th>{{ t('settingsContent.gateway.egress.priority') }}</th><th>{{ t('settingsContent.gateway.egress.requests') }}</th><th>{{ t('settingsContent.gateway.egress.tunnels') }}</th></tr></thead>
          <tbody>
            <tr v-for="device in snapshot.devices" :key="device.id">
              <td>
                {{ device.name }}{{ device.local ? t('settingsContent.gateway.egress.thisDevice') : '' }}
                <small v-if="!device.local">{{ connectionLabels[device.state] || device.state }}</small>
              </td>
              <td>
                <template v-if="device.routing">
                  {{ device.routing.priority > 0 ? t('settingsContent.gateway.egress.preferred') : device.routing.priority < 0 ? t('settingsContent.gateway.egress.deprioritized') : t('settingsContent.gateway.egress.unverified') }}
                  <small v-if="device.routing.last_outcome">{{ outcomes[device.routing.last_outcome] || device.routing.last_outcome }}</small>
                  <small v-if="device.routing.consecutive_failures">{{ t('settingsContent.gateway.egress.failures') }} {{ device.routing.consecutive_failures }} 次</small>
                </template>
                <template v-else>—</template>
              </td>
              <td v-if="device.load">{{ t('settingsContent.gateway.egress.processing') }} {{ device.load.model_in_flight }} {{ t('settingsContent.gateway.egress.queued') }} {{ device.load.model_queued }}</td>
              <td v-if="device.load">
                {{ device.load.inbound + device.load.outbound }} / {{ device.load.capacity }}
                <small>{{ t('settingsContent.gateway.egress.inbound') }} {{ device.load.inbound }} {{ t('settingsContent.gateway.egress.outbound') }} {{ device.load.outbound }}</small>
              </td>
              <td v-else colspan="2">{{ device.load_status === 'available' ? '—' : loadLabels[device.load_status] }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <h4>{{ t('settingsContent.gateway.egress.recent') }}</h4>
      <p v-if="!snapshot.events.length">{{ t('settingsContent.gateway.egress.empty') }}</p>
      <div v-else class="table-wrap">
        <table>
          <thead><tr><th>{{ t('settingsContent.gateway.egress.time') }}</th><th>{{ t('settingsContent.gateway.egress.source') }}</th><th>{{ t('settingsContent.gateway.egress.condition') }}</th><th>{{ t('settingsContent.gateway.egress.destination') }}</th><th>{{ t('settingsContent.gateway.egress.result') }}</th></tr></thead>
          <tbody>
            <tr v-for="event in snapshot.events" :key="event.id">
              <td><time :datetime="event.at">{{ new Date(event.at).toLocaleString() }}</time></td>
              <td>{{ event.source }}<small>{{ event.host || '—' }}</small></td>
              <td>{{ triggerLabels[event.trigger] || event.trigger }}</td>
              <td :title="event.target_id || undefined">{{ event.target_name || '—' }}</td>
              <td>{{ outcomes[event.outcome] || event.outcome }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
  </section>
</template>

<style scoped>
.gateway-egress { display: grid; gap: 10px; min-width: 0; }
header { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
h3, h4, p { margin: 0; }
.table-wrap { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; text-align: left; font-size: 13px; }
th, td { padding: 8px; border-bottom: 1px solid var(--border-subtle); vertical-align: top; }
time { white-space: nowrap; }
small { display: block; margin-top: 3px; color: var(--text-secondary); }
[role='alert'] { color: var(--danger-color); }
</style>

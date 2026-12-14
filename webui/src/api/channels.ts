import type { PasteAgentConfig } from '../apiTypes'
import { apiFetch, getActiveApiBase } from './http'

export type ChannelReceiverStatus = {
  ok?: boolean
  key?: string
  running?: boolean
  channel?: string
  account_id?: string
  last_error?: string
  last_message_at?: string
}

export type ChannelLoginStartResponse = {
  session_key: string
  qrcode_url: string
  message?: string
}

export type ChannelLoginWaitResponse = {
  connected: boolean
  status?: string
  account_id?: string
  message?: string
}

export async function controlChannelReceiver(
  graphId: string,
  nodeId: string,
  action: 'start' | 'stop' | 'status',
): Promise<ChannelReceiverStatus> {
  return apiFetch(`/api/channels/receivers/${encodeURIComponent(graphId)}/${encodeURIComponent(nodeId)}/control`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
}

export async function startChannelLogin(
  graphId: string,
  nodeId: string,
  accountId?: string,
  force = false,
): Promise<ChannelLoginStartResponse> {
  return apiFetch(`/api/channels/receivers/${encodeURIComponent(graphId)}/${encodeURIComponent(nodeId)}/login/start`, {
    method: 'POST',
    body: JSON.stringify({ account_id: accountId || '', force }),
  })
}

export async function waitChannelLogin(
  graphId: string,
  nodeId: string,
  sessionKey: string,
  timeoutSeconds = 60,
): Promise<ChannelLoginWaitResponse> {
  return apiFetch(`/api/channels/receivers/${encodeURIComponent(graphId)}/${encodeURIComponent(nodeId)}/login/wait`, {
    method: 'POST',
    body: JSON.stringify({ session_key: sessionKey, timeout_seconds: timeoutSeconds }),
  })
}

export async function getPasteAgentConfig(): Promise<PasteAgentConfig> {
  const baseUrl = getActiveApiBase()
  let res: any
  try {
    res = await apiFetch('/api/paste-agent/config')
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error || 'unknown error')
    throw new Error(`Failed to load PasteAgent config from ${baseUrl || 'current origin'}: ${message}`)
  }
  if (!res || typeof res !== 'object' || !res.config || typeof res.config !== 'object') {
    throw new Error(`PasteAgent config response from ${baseUrl || 'current origin'} is missing object field "config"`)
  }
  return res.config as PasteAgentConfig
}

export async function updatePasteAgentConfig(
  payload: Partial<PasteAgentConfig>,
): Promise<{ ok: boolean; config: PasteAgentConfig }> {
  return apiFetch('/api/paste-agent/config', {
    method: 'POST',
    body: JSON.stringify(payload || {}),
  })
}

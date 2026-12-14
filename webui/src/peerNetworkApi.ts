import { getActiveApiBase, requestApiJson } from './api'

export interface PeerGrant {
  peer_id: string
  name: string
  read_only: boolean
  share_billing: boolean
  graph_ids: string[]
}
export interface PeerLanAddress { ip: string; port: number }
export interface PeerInfo extends PeerGrant { paired: boolean; has_grant: boolean; state: string; error: string; lan?: PeerLanAddress | null }
export interface PeerSettings {
  enabled: boolean
  server_ip: string
  display_name: string
}
export function isDeviceCode(value: string): boolean {
  return /^[0-9a-f]{64}$/.test(value)
}
export type PairCommand =
  | { target: string; action: 'invite' }
  | { target: string; action: 'accept' | 'decline' | 'remove'; invitation: string }
export interface PairDevice {
  peer_id: string
  name: string
  invitation: string
  state: 'incoming' | 'outgoing' | 'linked' | 'declined'
}
export interface PeerStatus {
  can_manage_accounts?: boolean
  pairing_ready: boolean
  cloud_pairing: PairDevice[]
  lan_pairing: PairDevice[]
  peer_id: string
  settings: PeerSettings
  peers: PeerInfo[]
  coordinator_connected: boolean
  portal_board: boolean
  error: string
  enrollment_state: 'disconnected' | 'approved' | 'rejected'
  device_name: string
}
export interface PeerNode { id: string; name: string; state: string; pending_count: number }
export interface PeerConversation { text: string; live_message: string; history_complete: boolean; state: string }

export function peerApi<T>(path = '', method = 'GET', payload?: unknown): Promise<T> {
  // Mutations intentionally have no automatic network retries.
  return requestApiJson(getActiveApiBase(), `/api/peers${path}`, {
    method, ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
  }) as Promise<T>
}
export function callPeer<T>(peer: string, call: Record<string, unknown>): Promise<T> {
  return peerApi<T>(`/${encodeURIComponent(peer)}/call`, 'POST', call)
}

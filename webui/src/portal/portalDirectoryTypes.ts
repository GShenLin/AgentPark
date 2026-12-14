export interface Device { peer_id: string; name: string; portal_board: boolean; stun_urls: string[] }
export interface Enrollment { peer_id: string; name: string; state: 'approved' | 'rejected'; read_only?: boolean; last_seen?: number; requested_at: number }

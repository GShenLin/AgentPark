import { describe, expect, it } from 'vitest'
import { isInterconnectedRemote, sameSyncSelection, needsSyncUsername, syncRemoteLabel } from './nodeSyncApi'

describe('sync preview selection identity', () => {
  it('survives sorted server JSON keys and distinguishes scope and endpoint changes', () => {
    const browser = { remote_id: 'remote-a', graph_id: 'graph-a', node_id: 'Agent' }
    const persisted = { graph_id: 'graph-a', node_id: 'Agent', remote_id: 'remote-a' }
    expect(sameSyncSelection(browser, persisted)).toBe(true)
    expect(sameSyncSelection(browser, { ...persisted, node_id: null })).toBe(false)
    expect(sameSyncSelection(browser, { ...persisted, remote_id: 'remote-b' })).toBe(false)
    expect(sameSyncSelection(browser, { ...persisted, graph_id: 'graph-b' })).toBe(false)
  })
  it('unifies paired LAN/cloud peers and remote devices without requiring usernames', () => {
    expect(needsSyncUsername('default')).toBe(false)
    expect(needsSyncUsername('office')).toBe(true)
    expect(needsSyncUsername('cloud:server:device')).toBe(false)
    expect(needsSyncUsername('peer:' + 'a'.repeat(64))).toBe(false)

    const cloudDevice = {
      id: 'cloud:server:device', name: '开发电脑', kind: 'cloud' as const,
      address: 'https://example.test', available: true, state: '在线',
    }
    const lanPeerWithAddress = {
      id: 'peer:' + 'a'.repeat(64), name: '工作站', kind: 'peer' as const, connection_kind: 'lan' as const,
      address: '192.168.1.20:8788', available: true, state: '已连接',
    }
    const lanPeerRecipient = {
      id: 'peer:' + 'b'.repeat(64), name: '笔记本', kind: 'peer' as const, connection_kind: 'lan' as const,
      address: '', available: true, state: '已连接',
    }
    const cloudPeer = {
      id: 'peer:' + 'c'.repeat(64), name: '远程主机', kind: 'peer' as const, connection_kind: 'cloud' as const,
      address: 'https://example.test', available: true, state: '可连接',
    }
    const localDevice = {
      id: 'default', name: 'Default', kind: 'local' as const,
      address: '127.0.0.1:8788', available: true, state: '',
    }

    expect(isInterconnectedRemote(cloudDevice)).toBe(true)
    expect(isInterconnectedRemote(lanPeerWithAddress)).toBe(true)
    expect(isInterconnectedRemote(cloudPeer)).toBe(true)
    expect(isInterconnectedRemote(localDevice)).toBe(false)

    expect(syncRemoteLabel(cloudDevice)).toBe('开发电脑 · 远程设备 · 在线')
    expect(syncRemoteLabel(lanPeerWithAddress)).toBe('工作站 · 局域网互联 · 192.168.1.20:8788 · 已连接')
    expect(syncRemoteLabel(lanPeerRecipient)).toBe('笔记本 · 局域网互联 · 已连接')
    expect(syncRemoteLabel(cloudPeer)).toBe('远程主机 · 远程互联 · 可连接')
  })
})

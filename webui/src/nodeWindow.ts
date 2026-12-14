import { getActiveApiBase, requestApiJson } from './api'

export type NodeWindowTarget = { graphId: string; nodeId: string; requestId?: string; fullScreen?: boolean }
export type NodeWindowResizeEdge = 'n' | 's' | 'e' | 'w' | 'ne' | 'nw' | 'se' | 'sw'
export interface NodeWindowBridge {
  readonly target: NodeWindowTarget
  onSessionRequested(listener: (sessionId: string) => void): () => void
  onVisibilityChanged(listener: (visible: boolean) => void): () => void
  ready(): void
  fail(message: string): void
  setMode(mode: 'card' | 'conversation', width: number, height: number, noteHeight?: number): Promise<boolean>
  retarget(nodeId: string): Promise<void>
  toggleFullScreen(): Promise<boolean>
  beginDrag(): void
  moveDrag(): void
  endDrag(): void
  beginResize(edge: NodeWindowResizeEdge): void
  moveResize(): void
  endResize(): void
  minimize(): void
  getAlwaysOnTop(): Promise<boolean>
  setAlwaysOnTop(enabled: boolean): Promise<boolean>
  openInBrowser(): Promise<void>
  openInWorkspace?(sessionId?: string): Promise<void>
  copyText(text: string): Promise<void>
  close(): void
}
declare global { interface Window { agentParkNodeWindow?: NodeWindowBridge } }

export async function openNodeWindow(nodeId: string, graphId: string): Promise<void> {
  const result = await requestApiJson(getActiveApiBase(),
    `/api/nodes/instances/${encodeURIComponent(nodeId)}/open-window?graph_id=${encodeURIComponent(graphId)}`,
    { method: 'POST' })
  if (result.ok !== true) throw new Error('智能体窗口未确认就绪。')
}

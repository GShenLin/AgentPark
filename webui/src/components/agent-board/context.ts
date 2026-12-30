import type { InjectionKey, Ref } from 'vue'
import type {
  MessageEnvelope,
  NodeConfigChangeResponse,
  NodeInfo,
  GraphConfig,
  NodeInstanceConfig,
  NodeInstanceState,
  RuntimeEvent,
  RuntimeToolCall,
  ProviderRequestSummary,
  ProviderRequestTotals,
} from '../../api'
import type { BoardGridSettings, NodeGridUi } from './boardGrid'
import type { NodeNotes } from '../../nodeNotes'
import type { BoardGroups } from '../../groups/useBoardGroups'
import type { MessageSendTiming } from '../../messageSendTiming'
import type { useBoardViewport } from './useBoardViewport'

export type LinkEndpoint = {
  node: string
  index: number
}

export type LinkItem = {
  id: string
  from: LinkEndpoint
  to: LinkEndpoint
}

export type LinkSession = {
  from: LinkEndpoint
  pointerId: number
  startX: number
  startY: number
  currentX: number
  currentY: number
}

export type NodeCard = {
  id: string
  typeId: string
  name: string
  inputNum: number
  outputNum: number
  ui: NodeGridUi
  last_message: string | null
  lastOutputResources?: Record<string, unknown>[]
  lastRuntimeEvent?: RuntimeEvent | null
  runtimeEvents?: RuntimeEvent[]
  runtimeToolCalls?: RuntimeToolCall[]
  providerRequestSummaries?: ProviderRequestSummary[]
  providerRequestTotals?: ProviderRequestTotals | null
  providerId?: string
  mode?: string
  webSearch?: 'enabled' | 'disabled'
  thinking?: 'enabled' | 'disabled'
  reasoningEffort?: string
  instruction?: string
  systemPrompt?: string
  plugins?: string[]
  tools?: string[]
  mcpServers?: string[]
  workingPath?: string
  remoteEnabled?: boolean
  remoteWorkerId?: string
}

export type DragSession =
  | {
      itemId: string
      movingIds: string[]
      pointerId: number
      moved: boolean
      focusOnClick: boolean
    }
  | null

export type SelectAndFocusNodeOptions = {
  refreshConfig?: boolean
  focusViewport?: boolean
  sessionId?: string
}

export type ConversationSessionRequest = { graphId: string; nodeId: string; id: string }

export type NodeRunState = {
  runId: string
  nodeId: string
  status: 'running' | 'finished' | 'stopped' | 'error'
  canceled: boolean
}

export type AgentBoardContext = {
  groups: BoardGroups
  selectedNodeId: Ref<string | null>
  renamingNodeId: Ref<string | null>
  lastError: Ref<string | null>
  memoryMode: Ref<'agent' | 'file' | 'graph'>
  conversationSessionRequest: Ref<ConversationSessionRequest | null>
  graphSnapshot: Ref<GraphConfig | null>
  graphLoadRequest: Ref<GraphConfig | null>
  currentGraphId: Ref<string | null>
  currentGraphName: Ref<string | null>
  currentGraphWorkingPath: Ref<string>

  availableNodes: Ref<NodeInfo[]>
  nodes: Ref<NodeCard[]>
  links: Ref<LinkItem[]>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
  nodeNotes: Ref<NodeNotes>

  viewport: ReturnType<typeof useBoardViewport>
  canvasScale: Ref<number>
  gridSettings: Ref<BoardGridSettings>
  applyBoardLayoutDefaults: (value: unknown) => void
  selectionRect: Ref<{ x: number; y: number; width: number; height: number } | null>
  suppressClickUntil: Ref<number>
  dragSession: Ref<DragSession>
  dragHoverTargetId: Ref<string | null>
  linkSession: Ref<LinkSession | null>

  nodeStates: Ref<Record<string, NodeInstanceState>>
  nodeUnread: Readonly<Ref<Record<string, boolean>>>
  nodeDonePulse: Ref<Record<string, number>>
  nodeRuns: Ref<Record<string, NodeRunState>>
  selectedNodeWorkingPath: Ref<string>
  selectedNodeWorkingPathRevision: Ref<number>

  selectNode: (id: string) => void
  selectAndFocusNode: (id: string, options?: SelectAndFocusNodeOptions) => Promise<boolean>
  focusNodeInViewport: (id: string) => Promise<boolean>
  cancelBoardViewportScroll: () => void
  openNodeSettings: (id: string) => void
  startGroupChat?: (graphId: string, nodeId: string) => void
  canConfigure?: Readonly<Ref<boolean>>
  openWorkFolder: (id: string) => Promise<void>
  setNodePrivacy: (id: string, privateNode: boolean) => Promise<void>
  openGraphPanel: () => void
  triggerNode: (nodeId: string) => Promise<void>
  startClockNode: (nodeId: string) => Promise<void>
  createNodeFromPalette: (typeId: string, nodeName: string, fields?: Record<string, unknown>) => Promise<string | null>
  createNodeAtPosition: (
    typeId: string,
    nodeName: string,
    point: { x: number; y: number },
    fields?: Record<string, unknown>,
  ) => Promise<string | null>
  previewMessage: (value: string | null) => string
  onNodePaletteDragStart: (node: NodeInfo, event: DragEvent) => void
  sendNodeMessage: (nodeId: string, message: string | MessageEnvelope, timing?: MessageSendTiming) => Promise<void>
  renameNodeCard: (nodeId: string, nextName: string) => Promise<void>
  startNodeRename: (nodeId: string) => void
  finishNodeRename: (nodeId: string) => void
  duplicateNodeCard: (nodeId: string) => Promise<string | null>
  setNodeNote: (nodeId: string, note: string) => Promise<void>
  deleteNodeCard: (nodeId: string, graphId: string) => Promise<void>
  refreshNodeConfigsAndMemory: () => Promise<void>
  ensureNodeConfig: (nodeId: string) => Promise<void>
  refreshNodeConfig: (nodeId: string, options?: { signal?: AbortSignal }) => Promise<void>
  setNodeFields: (nodeId: string, fields: Record<string, unknown>) => Promise<NodeConfigChangeResponse | void>
  clearNodeFields: (nodeId: string, fields: string[]) => Promise<NodeConfigChangeResponse | void>

  isDragging: (id: string) => boolean
  isNodeSelected: (id: string) => boolean
  itemStyle: (id: string) => Record<string, string | number>
  resizeNodeCard: (
    id: string,
    size: { width: number; height: number },
    options?: { persist?: boolean },
  ) => Promise<void> | void
  onItemClick: (id: string, event: MouseEvent) => void
  onItemPointerDown: (id: string, event: PointerEvent) => void

  onBoardPointerMove: (event: PointerEvent) => void
  onBoardPointerLeave: () => void
  onBoardMouseDownCapture: (event: MouseEvent) => void
  onBoardDragOver: (event: DragEvent) => void
  onBoardDrop: (event: DragEvent) => void
  onNodeCardDragOver: (id: string, event: DragEvent) => void
  onNodeCardDrop: (id: string, event: DragEvent) => Promise<void>

  startLink: (id: string, outputIndex: number, event: PointerEvent) => void
  completeLink: (targetId: string, inputIndex: number, event: PointerEvent) => void
  linkPath: (link: LinkItem) => string
  activeLinkPath: () => string
  detachLinks: (id: string) => void
  addOutputRoute: (sourceId: string) => Promise<void>
  updateOutputRoute: (
    routeId: string,
    patch: { outputIndex?: number; targetNodeId?: string; inputIndex?: number },
  ) => Promise<void>
  removeOutputRoute: (routeId: string) => Promise<void>

  linkFlows: Ref<{ id: string; linkId: string }[]>
  LINK_FLOW_DURATION_MS: number
  LINK_FLOW_BUBBLES: number[]

  isNodeRunning: (nodeId: string) => boolean
  isNodeWorking: (nodeId: string) => boolean
  isClockNode: (nodeId: string) => boolean
  isClockRunning: (nodeId: string) => boolean
  isNodeStopped: (nodeId: string) => boolean
  toggleNodeStop: (nodeId: string) => Promise<void>
  stopNodeWork: (nodeId: string) => Promise<void>
}

export const AgentBoardKey: InjectionKey<AgentBoardContext> = Symbol('AgentBoardContext')

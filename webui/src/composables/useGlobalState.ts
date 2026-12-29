import { ref } from 'vue'
import type { LiveResponseState } from '../liveResponses'
import type { ProviderInfo, GraphConfig, LiveActivityBlock, MessageEnvelope } from '../api'

import type { MessageAttachment } from './messageAttachments'

export type GraphNodeFocusRequest = { graphId: string; nodeId: string; nonce: number; sessionId?: string; settings?: boolean }

export type NodeGraphDragState = {
  sourceGraphId: string
  nodeId: string
  moved: boolean
  clientX: number
  clientY: number
}

export type NodeGraphMoveRequest = {
  sourceGraphId: string
  targetGraphId: string
  nodeId: string
  nonce: number
}

const selectedNodeId = ref<string | null>(null)
const currentSessionId = ref<string | null>(null)
const providers = ref<ProviderInfo[]>([])
const availableTools = ref<string[]>([])
const lastError = ref<string | null>(null)

const memoryText = ref('')
const memoryMessages = ref<MessageEnvelope[]>([])
const memoryLiveMessage = ref('')
const memoryThinkingMessage = ref('')
const memoryActivityMessage = ref('')
const memoryActivityBlocks = ref<LiveActivityBlock[]>([])
const memoryLiveResponses = ref<LiveResponseState>({})
const memoryInteractiveSessionId = ref('')
const memoryInteractiveSending = ref(false)
const memoryTitle = ref('')
const memoryMeta = ref<string | null>(null)
const memoryReadReceipt = ref<{ graphId: string; nodeId: string; receipt: string } | null>(null)
const memoryMode = ref<'agent' | 'file' | 'graph'>('graph')
const memoryRefreshRequest = ref(0)
const memoryLiveRefreshRequest = ref(0)
const agentImages = ref<string[]>([])
const graphSnapshot = ref<GraphConfig | null>(null)
const graphLoadRequest = ref<GraphConfig | null>(null)
const graphNodeFocusRequest = ref<GraphNodeFocusRequest | null>(null)
const currentGraphId = ref<string | null>('default')
const currentGraphName = ref<string | null>('default')
const currentGraphWorkingPath = ref('')
const nodeSettingsRequest = ref<{ id: string; nonce: number } | null>(null)
const nodeCreationRequest = ref<{ projectId: string | null } | null>(null)
const nodeEditorInputText = ref('')
const nodeEditorAttachments = ref<MessageAttachment[]>([])
const nodeEditorAttachmentDrafts = ref<Record<string, MessageAttachment[]>>({})
const nodeTriggerInputs = ref<Record<string, string>>({})
const nodeEditorSelectedSkills = ref<string[]>([])
const nodeEditorSkillDrafts = ref<Record<string, string[]>>({})
const nodeConfigDockWidth = ref(360)
const nodeGraphDrag = ref<NodeGraphDragState | null>(null)
const nodeGraphDropTargetId = ref('')
const nodeGraphMoveRequest = ref<NodeGraphMoveRequest | null>(null)
const nodeGraphMoveInProgress = ref(false)

export function useGlobalState() {
  return {
    selectedNodeId,
    currentSessionId,
    providers,
    availableTools,
    lastError,
    memoryText,
    memoryMessages,
    memoryLiveMessage,
    memoryThinkingMessage,
    memoryActivityMessage,
    memoryActivityBlocks,
    memoryLiveResponses,
    memoryInteractiveSessionId,
    memoryInteractiveSending,
    memoryTitle,
    memoryMeta,
    memoryReadReceipt,
    memoryMode,
    memoryRefreshRequest,
    memoryLiveRefreshRequest,
    agentImages,
    graphSnapshot,
    graphLoadRequest,
    graphNodeFocusRequest,
    currentGraphId,
    currentGraphName,
    currentGraphWorkingPath,
    nodeSettingsRequest,
    nodeCreationRequest,
    nodeEditorInputText,
    nodeEditorAttachments,
    nodeEditorAttachmentDrafts,
    nodeTriggerInputs,
    nodeEditorSelectedSkills,
    nodeEditorSkillDrafts,
    nodeConfigDockWidth,
    nodeGraphDrag,
    nodeGraphDropTargetId,
    nodeGraphMoveRequest,
    nodeGraphMoveInProgress,
  }
}

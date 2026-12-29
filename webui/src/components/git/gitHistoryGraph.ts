import type { GitHistoryCommit } from '../../api/git'

export type GitGraphSegment = {
  fromLane: number
  toLane: number
  colorIndex: number
}

export type GitGraphRowLayout = {
  commit: GitHistoryCommit
  lane: number
  colorIndex: number
  laneCount: number
  incoming: GitGraphSegment[]
  outgoing: GitGraphSegment[]
  isMerge: boolean
}

export const GRAPH_LANE_COLORS = [
  '#3b82f6',
  '#22c55e',
  '#f59e0b',
  '#a855f7',
  '#ec4899',
  '#06b6d4',
  '#f97316',
  '#84cc16',
] as const

export const GRAPH_LANE_GAP = 13
export const GRAPH_LANE_PAD_X = 9
export const GRAPH_ROW_HEIGHT = 42

type LaneSlot = {
  hash: string
  colorIndex: number
}

function allocateFreeLane(lanes: Array<LaneSlot | null>): number {
  const freeIndex = lanes.findIndex(slot => slot === null)
  return freeIndex >= 0 ? freeIndex : lanes.length
}

function trimTrailingNulls(lanes: Array<LaneSlot | null>): Array<LaneSlot | null> {
  let end = lanes.length
  while (end > 0 && lanes[end - 1] === null) end -= 1
  return lanes.slice(0, end)
}

export function buildGitHistoryGraph(commits: GitHistoryCommit[]): {
  rows: GitGraphRowLayout[]
  maxLaneCount: number
} {
  let activeLanes: Array<LaneSlot | null> = []
  let nextColor = 0
  let maxLaneCount = 1
  const rows: GitGraphRowLayout[] = []

  for (const commit of commits) {
    const matchingIndices: number[] = []
    for (let idx = 0; idx < activeLanes.length; idx += 1) {
      if (activeLanes[idx]?.hash === commit.hash) matchingIndices.push(idx)
    }

    let lane: number
    let colorIndex: number
    if (matchingIndices.length > 0) {
      lane = matchingIndices[0]!
      colorIndex = activeLanes[lane]!.colorIndex
    } else {
      lane = allocateFreeLane(activeLanes)
      colorIndex = nextColor++
    }

    const incoming: GitGraphSegment[] = []
    for (let idx = 0; idx < activeLanes.length; idx += 1) {
      const slot = activeLanes[idx]
      if (!slot) continue
      if (slot.hash === commit.hash) {
        incoming.push({ fromLane: idx, toLane: lane, colorIndex: slot.colorIndex })
      } else {
        incoming.push({ fromLane: idx, toLane: idx, colorIndex: slot.colorIndex })
      }
    }

    const nextLanes: Array<LaneSlot | null> = activeLanes.map(slot => (slot && slot.hash === commit.hash ? null : slot))
    const passthroughs = new Map<number, LaneSlot>()
    for (let idx = 0; idx < nextLanes.length; idx += 1) {
      const slot = nextLanes[idx]
      if (slot) passthroughs.set(idx, slot)
    }

    const outgoing: GitGraphSegment[] = []
    const parents = commit.parents ?? []
    if (parents.length > 0) {
      const firstParent = parents[0]!
      const existingIdx = nextLanes.findIndex(slot => slot?.hash === firstParent)
      if (existingIdx === -1) {
        while (nextLanes.length <= lane) nextLanes.push(null)
        nextLanes[lane] = { hash: firstParent, colorIndex }
        outgoing.push({ fromLane: lane, toLane: lane, colorIndex })
      } else if (existingIdx > lane) {
        const existingSlot = nextLanes[existingIdx]!
        while (nextLanes.length <= lane) nextLanes.push(null)
        nextLanes[lane] = { hash: firstParent, colorIndex }
        nextLanes[existingIdx] = null
        passthroughs.delete(existingIdx)
        outgoing.push({ fromLane: lane, toLane: lane, colorIndex })
        outgoing.push({ fromLane: existingIdx, toLane: lane, colorIndex: existingSlot.colorIndex })
      } else {
        outgoing.push({ fromLane: lane, toLane: existingIdx, colorIndex })
      }

      for (const mergeParent of parents.slice(1)) {
        const existingMergeIdx = nextLanes.findIndex(slot => slot?.hash === mergeParent)
        if (existingMergeIdx >= 0) {
          outgoing.push({
            fromLane: lane,
            toLane: existingMergeIdx,
            colorIndex: nextLanes[existingMergeIdx]!.colorIndex,
          })
        } else {
          const mergeLane = allocateFreeLane(nextLanes)
          const mergeColor = nextColor++
          while (nextLanes.length <= mergeLane) nextLanes.push(null)
          nextLanes[mergeLane] = { hash: mergeParent, colorIndex: mergeColor }
          outgoing.push({ fromLane: lane, toLane: mergeLane, colorIndex: mergeColor })
        }
      }
    }

    for (const [idx, slot] of passthroughs.entries()) {
      outgoing.push({ fromLane: idx, toLane: idx, colorIndex: slot.colorIndex })
    }

    const rowMaxLane = Math.max(
      lane,
      ...incoming.map(seg => Math.max(seg.fromLane, seg.toLane)),
      ...outgoing.map(seg => Math.max(seg.fromLane, seg.toLane)),
    )
    const laneCount = rowMaxLane + 1
    if (laneCount > maxLaneCount) maxLaneCount = laneCount

    rows.push({
      commit,
      lane,
      colorIndex,
      laneCount,
      incoming,
      outgoing,
      isMerge: parents.length > 1,
    })

    activeLanes = trimTrailingNulls(nextLanes)
  }

  return { rows, maxLaneCount }
}

export function laneColor(colorIndex: number): string {
  const safe = Math.abs(colorIndex) % GRAPH_LANE_COLORS.length
  return GRAPH_LANE_COLORS[safe]!
}

export function laneCenterX(lane: number): number {
  return GRAPH_LANE_PAD_X + lane * GRAPH_LANE_GAP
}

export function graphSvgWidth(laneCount: number): number {
  const clamped = Math.max(1, Math.min(laneCount, 8))
  return GRAPH_LANE_PAD_X * 2 + (clamped - 1) * GRAPH_LANE_GAP
}

export function segmentPath(segment: GitGraphSegment, half: 'incoming' | 'outgoing', rowHeight = GRAPH_ROW_HEIGHT): string {
  const midY = rowHeight / 2
  const x1 = laneCenterX(segment.fromLane)
  const x2 = laneCenterX(segment.toLane)
  const y1 = half === 'incoming' ? 0 : midY
  const y2 = half === 'incoming' ? midY : rowHeight
  if (x1 === x2) {
    return `M ${x1} ${y1} L ${x2} ${y2}`
  }
  const cy = (y1 + y2) / 2
  return `M ${x1} ${y1} C ${x1} ${cy}, ${x2} ${cy}, ${x2} ${y2}`
}

export function formatRelativeCommitTime(isoDate: string, locale = 'zh-CN', nowMs = Date.now()): string {
  if (!isoDate) return ''
  const parsed = Date.parse(isoDate)
  if (!Number.isFinite(parsed)) return ''
  const diffSec = Math.max(0, Math.floor((nowMs - parsed) / 1000))
  const isZh = locale.toLowerCase().startsWith('zh')
  if (diffSec < 60) return isZh ? '刚刚' : 'just now'
  const diffMin = Math.floor(diffSec / 60)
  if (diffMin < 60) return isZh ? `${diffMin}分钟前` : `${diffMin}m`
  const diffHour = Math.floor(diffMin / 60)
  if (diffHour < 24) return isZh ? `${diffHour}小时前` : `${diffHour}h`
  const diffDay = Math.floor(diffHour / 24)
  if (diffDay < 30) return isZh ? `${diffDay}天前` : `${diffDay}d`
  const diffMonth = Math.floor(diffDay / 30)
  if (diffMonth < 12) return isZh ? `${diffMonth}个月前` : `${diffMonth}mo`
  const diffYear = Math.floor(diffDay / 365)
  return isZh ? `${diffYear}年前` : `${diffYear}y`
}

export function formatCommitTimestamp(isoDate: string): string {
  if (!isoDate) return ''
  const date = new Date(isoDate)
  if (Number.isNaN(date.getTime())) return isoDate
  const yyyy = date.getFullYear()
  const mm = String(date.getMonth() + 1).padStart(2, '0')
  const dd = String(date.getDate()).padStart(2, '0')
  const hh = String(date.getHours()).padStart(2, '0')
  const min = String(date.getMinutes()).padStart(2, '0')
  return `${yyyy}-${mm}-${dd} ${hh}:${min}`
}

<script setup lang="ts">
import { computed } from 'vue'
import type { GitHistoryCommit } from '../../api/git'
import { useI18n } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import {
  buildGitHistoryGraph,
  formatCommitTimestamp,
  formatRelativeCommitTime,
  GRAPH_ROW_HEIGHT,
  graphSvgWidth,
  laneCenterX,
  laneColor,
  segmentPath,
} from './gitHistoryGraph'

const props = defineProps<{
  commits: GitHistoryCommit[]
  selectedHash: string | null
  loading: boolean
  loadingMore: boolean
  hasMore: boolean
  error: string
  expanded: boolean
}>()

const emit = defineEmits<{
  (event: 'toggle'): void
  (event: 'select', commit: GitHistoryCommit): void
  (event: 'load-more'): void
}>()

const { locale, t } = useI18n()

const graph = computed(() => buildGitHistoryGraph(props.commits))
const svgWidth = computed(() => graphSvgWidth(graph.value.maxLaneCount))
const dotCenterY = GRAPH_ROW_HEIGHT / 2

function commitTitle(commit: GitHistoryCommit): string {
  const parts = [commit.subject]
  const meta = [commit.short_hash, commit.author_name, formatCommitTimestamp(commit.authored_at)]
    .filter(Boolean)
    .join(' · ')
  if (meta) parts.push(meta)
  return parts.join('\n')
}
</script>

<template>
  <section :class="['git-history-section', !expanded && 'is-collapsed']">
    <button
      type="button"
      class="git-section-toggle"
      :aria-expanded="expanded"
      @click="emit('toggle')"
    >
      <span class="git-section-chevron">{{ expanded ? '▾' : '▸' }}</span>
      <span class="git-section-title">{{ t('git.historySectionTitle') }}</span>
      <span v-if="commits.length" class="git-group-count">{{ commits.length }}{{ hasMore ? '+' : '' }}</span>
    </button>

    <div v-if="expanded" class="git-history-list">
      <div v-if="loading && !commits.length" class="git-empty-list">
        {{ t('common.loading') }}
      </div>
      <div v-else-if="error && !commits.length" class="git-history-error" role="alert">
        {{ error }}
      </div>
      <div v-else-if="!commits.length" class="git-empty-list">
        {{ t('git.historyEmpty') }}
      </div>
      <template v-else>
        <div
          v-for="row in graph.rows"
          :key="row.commit.hash"
          :data-git-commit-hash="row.commit.hash"
          :class="[
            'git-history-row',
            selectedHash === row.commit.hash && 'is-selected',
            row.commit.is_head && 'is-head',
          ]"
          role="button"
          tabindex="0"
          :title="commitTitle(row.commit)"
          @click="emit('select', row.commit)"
          @keydown.enter.prevent="emit('select', row.commit)"
          @keydown.space.prevent="emit('select', row.commit)"
        >
          <svg
            class="git-history-svg"
            :width="svgWidth"
            :height="GRAPH_ROW_HEIGHT"
            :viewBox="`0 0 ${svgWidth} ${GRAPH_ROW_HEIGHT}`"
            aria-hidden="true"
          >
            <path
              v-for="(seg, idx) in row.incoming"
              :key="`in-${idx}`"
              :d="segmentPath(seg, 'incoming', GRAPH_ROW_HEIGHT)"
              :stroke="laneColor(seg.colorIndex)"
              fill="none"
              stroke-width="2"
              stroke-linecap="round"
            />
            <path
              v-for="(seg, idx) in row.outgoing"
              :key="`out-${idx}`"
              :d="segmentPath(seg, 'outgoing', GRAPH_ROW_HEIGHT)"
              :stroke="laneColor(seg.colorIndex)"
              fill="none"
              stroke-width="2"
              stroke-linecap="round"
            />
            <circle
              v-if="row.commit.is_head"
              :cx="laneCenterX(row.lane)"
              :cy="dotCenterY"
              r="6"
              fill="none"
              :stroke="laneColor(row.colorIndex)"
              stroke-width="1.5"
              opacity="0.65"
            />
            <circle
              :cx="laneCenterX(row.lane)"
              :cy="dotCenterY"
              :r="row.isMerge ? 3.8 : 3.5"
              :fill="row.isMerge ? 'var(--bg-secondary)' : laneColor(row.colorIndex)"
              :stroke="laneColor(row.colorIndex)"
              :stroke-width="row.isMerge ? 2 : 1.5"
            />
          </svg>

          <div class="git-history-content">
            <div class="git-history-top">
              <span
                v-for="refItem in row.commit.refs"
                :key="`${refItem.kind}:${refItem.name}`"
                :class="['git-ref-pill', `ref-${refItem.kind}`]"
              >
                {{ refItem.name }}
              </span>
              <span class="git-history-subject">{{ row.commit.subject }}</span>
            </div>
            <div class="git-history-meta">
              <span class="git-history-hash">{{ row.commit.short_hash }}</span>
              <span v-if="row.commit.author_name" class="git-history-author">{{ row.commit.author_name }}</span>
              <span v-if="row.commit.authored_at" class="git-history-time">
                {{ formatRelativeCommitTime(row.commit.authored_at, locale) }}
              </span>
            </div>
          </div>
        </div>

        <div v-if="hasMore" class="git-history-more">
          <ActionButton compact :disabled="loadingMore" @click="emit('load-more')">
            {{ loadingMore ? t('git.historyLoadingMore') : t('git.historyLoadMore') }}
          </ActionButton>
        </div>
      </template>
    </div>
  </section>
</template>

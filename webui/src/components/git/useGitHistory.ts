import { ref } from 'vue'
import {
  getNodeGitCommitDetail,
  getNodeGitHistory,
  type GitCommitDetailResponse,
  type GitHistoryCommit,
} from '../../api/git'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'

const HISTORY_PAGE_SIZE = 60

export function useGitHistory(options: {
  nodeId: () => string
  graphId: () => string
  vcs: () => 'auto' | 'git' | 'svn' | 'perforce'
}) {
  const commits = ref<GitHistoryCommit[]>([])
  const hasMore = ref(false)
  const loadingHistory = ref(false)
  const loadingMoreHistory = ref(false)
  const historyError = ref('')

  const selectedCommitHash = ref<string | null>(null)
  const commitDetail = ref<GitCommitDetailResponse | null>(null)
  const loadingCommitDetail = ref(false)
  const commitDetailError = ref('')

  let historyVersion = 0
  let detailVersion = 0

  async function loadHistory() {
    const version = ++historyVersion
    loadingHistory.value = true
    historyError.value = ''
    try {
      const res = await getNodeGitHistory(options.nodeId(), options.graphId(), {
        limit: HISTORY_PAGE_SIZE,
        skip: 0,
        vcs: options.vcs(),
      })
      if (version !== historyVersion) return
      commits.value = res.commits
      hasMore.value = res.has_more
    } catch (error) {
      if (version !== historyVersion) return
      historyError.value = appErrorMessage(error, t('git.loadHistoryFailed'))
    } finally {
      if (version === historyVersion) loadingHistory.value = false
    }
  }

  async function loadMoreHistory() {
    if (loadingHistory.value || loadingMoreHistory.value || !hasMore.value) return
    const version = historyVersion
    loadingMoreHistory.value = true
    historyError.value = ''
    try {
      const res = await getNodeGitHistory(options.nodeId(), options.graphId(), {
        limit: HISTORY_PAGE_SIZE,
        skip: commits.value.length,
        vcs: options.vcs(),
      })
      if (version !== historyVersion) return
      const existing = new Set(commits.value.map(item => item.hash))
      const appended = res.commits.filter(item => !existing.has(item.hash))
      commits.value = [...commits.value, ...appended]
      hasMore.value = res.has_more
    } catch (error) {
      if (version !== historyVersion) return
      historyError.value = appErrorMessage(error, t('git.loadHistoryFailed'))
    } finally {
      if (version === historyVersion) loadingMoreHistory.value = false
    }
  }

  async function selectCommit(commit: GitHistoryCommit) {
    selectedCommitHash.value = commit.hash
    const version = ++detailVersion
    loadingCommitDetail.value = true
    commitDetailError.value = ''
    if (commitDetail.value?.hash !== commit.hash) {
      commitDetail.value = null
    }
    try {
      const res = await getNodeGitCommitDetail(options.nodeId(), options.graphId(), commit.hash, options.vcs())
      if (version !== detailVersion) return
      commitDetail.value = res
    } catch (error) {
      if (version !== detailVersion) return
      commitDetail.value = null
      commitDetailError.value = appErrorMessage(error, t('git.loadCommitFailed'))
    } finally {
      if (version === detailVersion) loadingCommitDetail.value = false
    }
  }

  function clearSelectedCommit() {
    detailVersion += 1
    selectedCommitHash.value = null
    commitDetail.value = null
    loadingCommitDetail.value = false
    commitDetailError.value = ''
  }

  function resetHistory() {
    historyVersion += 1
    commits.value = []
    hasMore.value = false
    loadingHistory.value = false
    loadingMoreHistory.value = false
    historyError.value = ''
    clearSelectedCommit()
  }

  return {
    commits,
    hasMore,
    loadingHistory,
    loadingMoreHistory,
    historyError,
    selectedCommitHash,
    commitDetail,
    loadingCommitDetail,
    commitDetailError,
    loadHistory,
    loadMoreHistory,
    selectCommit,
    clearSelectedCommit,
    resetHistory,
  }
}

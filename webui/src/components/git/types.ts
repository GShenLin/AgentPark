import type { GitDiffScope } from '../../api/git'

export type GitFileSelection = {
  path: string
  scope: GitDiffScope
  statusCode: string
  originalPath?: string | null
  conflicted?: boolean
}

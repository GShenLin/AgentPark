import type { FileListResponse, NodeInstanceFileListResponse } from '../apiTypes'
import { apiFetch } from './http'

export type PromptLibraryKind = 'instruction' | 'system_prompt'

export async function listPrompts(kind: PromptLibraryKind): Promise<string[]> {
  const data = await apiFetch(`/api/config/prompts?kind=${encodeURIComponent(kind)}`)
  return (data?.prompts || []) as string[]
}

export async function getPrompt(kind: PromptLibraryKind, filename: string): Promise<string> {
  const data = await apiFetch(`/api/config/prompts/${encodeURIComponent(filename)}?kind=${encodeURIComponent(kind)}`)
  return (data?.content || '') as string
}

export async function savePrompt(kind: PromptLibraryKind, filename: string, content: string): Promise<void> {
  await apiFetch('/api/config/prompts', {
    method: 'POST',
    body: JSON.stringify({ kind, filename, content }),
  })
}

export async function listFiles(path?: string, search?: string): Promise<FileListResponse> {
  let url = path ? `/api/files?path=${encodeURIComponent(path)}` : '/api/files'
  if (search) url += (path ? '&' : '?') + `search=${encodeURIComponent(search)}`
  return apiFetch(url)
}

export async function listNodeInstanceFiles(nodeId: string, graphId: string): Promise<NodeInstanceFileListResponse> {
  const query = graphId ? `?graph_id=${encodeURIComponent(graphId)}` : ''
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/files${query}`)
}

export async function selectFolder(initialPath?: string): Promise<{ ok: boolean; path: string }> {
  return apiFetch('/api/files/select-folder', {
    method: 'POST',
    body: JSON.stringify({ initial_path: initialPath || '' }),
  })
}

export async function selectFile(initialPath?: string): Promise<{ ok: boolean; path: string }> {
  return apiFetch('/api/files/select-file', {
    method: 'POST',
    body: JSON.stringify({ initial_path: initialPath || '' }),
  })
}

export type FileReadContext = { nodeId: string; graphId: string }
export type FilePreviewKind = 'text' | 'image' | 'audio' | 'video' | 'pdf' | 'download'
export type FilePreview = { path: string; mime: string; can_open_containing_folder: boolean } & (
  { kind: 'text'; content: string } | { kind: Exclude<FilePreviewKind, 'text'> }
)

export async function previewFile(path: string, context?: FileReadContext): Promise<FilePreview> {
  const query = new URLSearchParams({ path })
  if (context) {
    query.set('node_id', context.nodeId)
    query.set('graph_id', context.graphId)
  }
  return apiFetch(`/api/files/preview?${query}`)
}

export async function openFileContainingFolder(path: string, context?: FileReadContext): Promise<void> {
  await apiFetch('/api/files/open-containing-folder', {
    method: 'POST',
    body: JSON.stringify({ path, node_id: context?.nodeId, graph_id: context?.graphId }),
  })
}

export async function saveFile(path: string, content: string): Promise<void> {
  await apiFetch('/api/files/write', {
    method: 'POST',
    body: JSON.stringify({ path, content }),
  })
}

export async function renameFilePath(oldPath: string, newPath: string): Promise<void> {
  await apiFetch('/api/files/rename', {
    method: 'POST',
    body: JSON.stringify({ old_path: oldPath, new_path: newPath }),
  })
}

export async function deleteFilePath(path: string, recursive = true): Promise<void> {
  await apiFetch('/api/files/delete', {
    method: 'POST',
    body: JSON.stringify({ path, recursive }),
  })
}

export type ClonedGithubRepository = {
  path: string
  name: string
  repository_url: string
}

export async function cloneGithubRepository(
  repositoryUrl: string,
  parentPath: string,
  folderName: string,
): Promise<ClonedGithubRepository> {
  return apiFetch('/api/files/git-clone', {
    method: 'POST',
    body: JSON.stringify({
      repository_url: repositoryUrl,
      parent_path: parentPath,
      folder_name: folderName,
    }),
  })
}

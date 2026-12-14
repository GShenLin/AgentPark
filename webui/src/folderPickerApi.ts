import { getActiveApiBase, listFiles, listRemoteWorkerDirectories, requestApiJson, type FileItem, type FileListResponse } from './api'

type DirectoryListing = FileListResponse & { parent_path?: string | null; roots?: FileItem[] }
type CreatedDirectory = { path: string; name: string; type: 'dir' }

/** Keep listing and creation bound to the same target device. */
export interface DirectoryAccess {
  list(path: string): Promise<DirectoryListing>
  create(parentPath: string, name: string): Promise<CreatedDirectory>
}

export const localDirectories: DirectoryAccess = {
  list: listFiles,
  create: (parentPath, name) => requestApiJson(getActiveApiBase(), '/api/files/directories', {
    method: 'POST', body: JSON.stringify({ parent_path: parentPath, name }),
  }),
}

export function remoteDirectories(workerId: string): DirectoryAccess {
  return {
    list: path => listRemoteWorkerDirectories(workerId, path),
    create: (parentPath, name) => requestApiJson(getActiveApiBase(), '/api/remote-workers/directories/create', {
      method: 'POST', body: JSON.stringify({ worker_id: workerId, parent_path: parentPath, name }),
    }),
  }
}

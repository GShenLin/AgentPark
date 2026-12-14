import { deleteGraph, type GraphInfo } from './api'
import { recordDeletionUndo } from './composables/useDeletionUndo'

export function canDeleteProject(project: Pick<GraphInfo, 'deletable' | 'readonly'>) {
  return project.deletable ?? !project.readonly
}

export async function deleteProjectWithUndo(project: Pick<GraphInfo, 'id' | 'name'>) {
  const result = await deleteGraph(project.id)
  if (result.undo_token) recordDeletionUndo({
    token: result.undo_token,
    kind: 'delete_graph',
    label: `graph ${project.name || project.id}`,
  })
  return result
}

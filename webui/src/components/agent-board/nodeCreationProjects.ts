import type { InjectionKey, Ref } from 'vue'
import type { GraphConfig, GraphInfo } from '../../api'

export type NodeCreationProjects = {
  projects: Ref<GraphInfo[]>
  create: (name: string, folder: string) => Promise<GraphConfig>
  activate: (graphId: string) => Promise<boolean>
}

export const NodeCreationProjectsKey: InjectionKey<NodeCreationProjects> = Symbol('NodeCreationProjects')

import type { NodeInfo } from '../apiTypes'
import { t, useI18n } from './index'
import { builtinNodesZh } from './locales/nodeCatalog'

const { locale } = useI18n()

function localizedNode(id: string) {
  return locale.value === 'zh-CN' && Object.prototype.hasOwnProperty.call(builtinNodesZh, id) ? builtinNodesZh[id] : undefined
}

export function nodeTypeName(node: Pick<NodeInfo, 'id' | 'name'>) {
  return localizedNode(node.id)?.[0] || node.name || node.id
}

export function nodeTypeTitle(node: Pick<NodeInfo, 'id' | 'name'>) {
  const name = nodeTypeName(node).trim()
  const suffix = t('board.nodeTypeTitleSuffix')
  if (name.toLowerCase().endsWith(suffix.toLowerCase())) return name
  return locale.value === 'zh-CN' ? `${name}${suffix}` : `${name} ${suffix}`
}

export function nodeTypeDescription(node: NodeInfo) {
  return localizedNode(node.id)?.[1] || node.description || ''
}

export function nodeSupportModeLabel(mode: string, sourceLabel = mode) {
  const key = `nodeCatalog.mode.${mode}`
  const translation = t(key)
  return translation === key ? sourceLabel : translation
}

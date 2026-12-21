export type ToolDefinition = { id: string; name: string; description: string; module: string }
export type Toolset = { description: string; tools: string[]; expose_mcp?: boolean }
export type Toolsets = Record<string, Toolset>
export const TOOLSET_MCP_PREFIX = 'toolset.'

export function readToolsets(data: Record<string, unknown>): Toolsets | null {
  if (data.deleted_toolsets !== undefined && (!Array.isArray(data.deleted_toolsets)
    || data.deleted_toolsets.some((name: unknown) => typeof name !== 'string'))) return null
  const sets = data.toolsets
  if (!sets || typeof sets !== 'object' || Array.isArray(sets)) return null
  if (Object.values(sets).some(value => !value || typeof value !== 'object'
    || typeof value.description !== 'string' || !Array.isArray(value.tools)
    || value.tools.some((tool: unknown) => typeof tool !== 'string')
    || (value.expose_mcp !== undefined && typeof value.expose_mcp !== 'boolean'))) return null
  return sets as Toolsets
}

export function toggleTool(set: Toolset, reference: string, selected: boolean): Toolset {
  return { ...set, tools: selected ? [...new Set([...set.tools, reference])] : set.tools.filter(id => id !== reference) }
}

export function setExposeMcp(set: Toolset, expose: boolean): Toolset {
  const next: Toolset = { description: set.description, tools: [...set.tools] }
  if (expose) next.expose_mcp = true
  return next
}

export function toolsetMcpServerName(id: string): string {
  return `${TOOLSET_MCP_PREFIX}${id}`
}

export function validToolsetId(id: string, sets: Toolsets): boolean {
  return /^[A-Za-z_][A-Za-z0-9_]*$/.test(id) && !Object.prototype.hasOwnProperty.call(sets, id)
}

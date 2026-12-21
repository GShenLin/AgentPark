import { describe, expect, it } from 'vitest'
import { groupedNodes } from '../src/groups/groupedNodes'
import type { AgentGroup } from '../src/groups/groupApi'

function department(id: string, y: number, members: string[], leader: string): AgentGroup {
  return { id, name: id, bounds: { x: 0, y, width: 300, height: 320 },
    members: members.map(node_id => ({ node_id, role: '' })), leader_id: leader,
    objective: '', knowledge_ids: [], tasks: [], revision: 1, private: false,
    dissolved: false, created_at: '', updated_at: '' }
}

describe('department membership views', () => {
  it('uses persisted department order and shows its leader before members', () => {
    const nodes = ['artist', 'director', 'CEO', 'new employee'].map(id => ({ id, name: id }))
    const result = groupedNodes(nodes, [department('content', 2, ['artist', 'director'], 'director'), department('office', 0, ['CEO'], 'CEO')])
    expect(result.map(section => section.id)).toEqual(['office', 'content', 'ungrouped'])
    expect(result[1]!.nodes.map(node => node.id)).toEqual(['director', 'artist'])
    expect(result[2]!.nodes[0]!.id).toBe('new employee')
    expect(nodes[0]!.id).toBe('artist')
  })
  it('retains empty departments when filtered and never fabricates missing employees', () => {
    const result = groupedNodes([{ id: 'CEO' }], [department('content', 0, ['missing'], 'missing')])
    expect(result[0]!.nodes).toEqual([])
    expect(result[1]!.nodes).toEqual([{ id: 'CEO' }])
  })
  it('keeps ungrouped boards usable and responds to a membership change', () => {
    const nodes = [{ id: 'employee' }]
    expect(groupedNodes(nodes, [])[0]!.group).toBeNull()
    expect(groupedNodes(nodes, [department('sales', 0, ['employee'], 'employee')]).map(section => section.id)).toEqual(['sales'])
  })
  it('displays dual-role nested leaders in both parent and child sections without marking them ungrouped', () => {
    const nodes = ['director', 'lead', 'coder', 'solo'].map(id => ({ id, name: id }))
    const groups = [
      department('top', 0, ['director', 'lead'], 'director'),
      department('sub', 1, ['lead', 'coder'], 'lead'),
    ]
    const sections = groupedNodes(nodes, groups)
    expect(sections.map(s => s.id)).toEqual(['top', 'sub', 'ungrouped'])
    expect(sections[0]!.nodes.map(n => n.id)).toEqual(['director', 'lead'])
    expect(sections[1]!.nodes.map(n => n.id)).toEqual(['lead', 'coder'])
    expect(sections[2]!.nodes.map(n => n.id)).toEqual(['solo'])
  })
})

import { readFileSync, readdirSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { parse as parseSfc } from '@vue/compiler-sfc'
import { baseParse, parserOptions, type ElementNode, type RootNode, type TemplateChildNode } from '@vue/compiler-dom'
import { expect, it } from 'vitest'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../src')
function files(directory: string): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap(entry => {
    const filename = path.join(directory, entry.name)
    return entry.isDirectory() ? files(filename) : [filename]
  })
}
function anchors(node: RootNode | TemplateChildNode): ElementNode[] {
  if (!('children' in node) || !Array.isArray(node.children)) return []
  return [
    ...(node.type === 1 && node.tag === 'a' ? [node] : []),
    ...node.children.flatMap(child => anchors(child as TemplateChildNode)),
  ]
}

// These are navigation or service URLs, rather than local file entry points.
const navigation = new Map([
  ['portal/PortalRoot.vue', new Set(['directoryHref', 'loginHref'])],
  ['portal/PortalDevicePicker.vue', new Set(['item.href', 'localWorkspaceHref'])],
  ['portal/PortalDirectory.vue', new Set(['localWorkspaceHref', 'loginHref'])],
  ['mobile/AndroidAppActions.vue', new Set(['action.href'])],
  ['mobile/PhoneBrowserPreview.vue', new Set(['workspaceUrl'])],
  ['mobile/MobileWorkspaceSections.vue', new Set(['phoneDeviceDirectoryPath'])],
  ['mobile/MobileWorkspace.vue', new Set(['phoneDeviceDirectoryPath'])],
  ['components/agent-board/NodeConfigSection.vue', new Set(['qrCodeUrl'])],
  ['components/KnowledgeSourceDialog.vue', new Set(['liveLink'])],
  ['components/settings/HarnessCliInstallCard.vue', new Set(['item.homepage'])],
  ['components/settings/LocalModelSettingsPanel.vue', new Set(['current.endpoint'])],
  ['components/settings/PeerNetworkPanel.vue', new Set(['portalUrl'])],
  ['components/WorkspacePhoneLink.vue', new Set(['downloadUrl'])],
  ['components/settings/ProviderOfficialAuthControl.vue', new Set(['loginLink.url'])],
])

it('requires every file-capable anchor to use shared interception or explicit download semantics', () => {
  const unclassified: string[] = []
  for (const filename of files(root).filter(file => file.endsWith('.vue'))) {
    const relative = path.relative(root, filename).replaceAll('\\', '/')
    const source = readFileSync(filename, 'utf-8')
    const template = parseSfc(source).descriptor.template
    if (!template) continue
    for (const anchor of anchors(baseParse(template.content, parserOptions))) {
      const binding = (name: string) => anchor.props.find(prop => prop.type === 7 && prop.name === name && prop.arg?.type === 4 && prop.arg.content === (name === 'on' ? 'click' : 'href'))
      const href = binding('bind')
      const click = binding('on')
      const expression = href?.type === 7 && href.exp?.type === 4 ? href.exp.content : ''
      if (anchor.props.some(prop => prop.type === 6 && prop.name === 'download')) continue
      if (click?.type === 7 && click.exp?.type === 4 && /^(?:interaction|markdownInteractions)\.handleClick$/.test(click.exp.content)) continue
      if (expression && navigation.get(relative)?.has(expression)) continue
      const staticHref = anchor.props.find(prop => prop.type === 6 && prop.name === 'href')
      if (staticHref?.type === 6 && /^(?:https?:|#|\/$)/.test(staticHref.value?.content || '')) continue
      unclassified.push(`${relative}:${anchor.loc.start.line}: ${expression || 'unclassified href'}`)
    }
    expect(source, `${relative} must not implement a separate file-opening policy`).not.toMatch(/\b(?:openLocalFile|localFileLinkFromAnchor)\b/)
  }
  expect(unclassified).toEqual([])
})

it('does not reintroduce imperative file launches or independent raw URL builders', () => {
  const declaredLaunches = new Set(['components/DesktopTopbar.vue', 'components/settings/useCodexOfficialAuth.ts',
    'components/settings/PeerWorkspaceButton.vue'])
  const violations: string[] = []
  for (const filename of files(root).filter(file => /\.(vue|ts)$/.test(file) && !file.endsWith('.test.ts'))) {
    const relative = path.relative(root, filename).replaceAll('\\', '/')
    const source = readFileSync(filename, 'utf-8')
    if (/\bwindow\.open\s*\(/.test(source) && !declaredLaunches.has(relative)) violations.push(`${relative}: undeclared imperative window launch`)
    if (/\/api\/files\/(?:open|read)(?=[\/'"?#\x60\s]|$)/.test(source)) violations.push(`${relative}: bypasses the preview contract`)
    if (/`[^`\n]*\/api\/files\/raw\?/.test(source) && relative !== 'fileHref.ts') violations.push(`${relative}: independent file URL builder`)
  }
  expect(violations).toEqual([])
})

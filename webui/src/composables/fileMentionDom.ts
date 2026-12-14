import { fileMentionParts } from '../fileMentions'

const referenceAttribute = 'data-file-mention'

type NodePosition = { start: number; end: number; boundaries?: number[] }

function block(node: Node): boolean {
  return node instanceof HTMLElement && ['DIV', 'P'].includes(node.tagName)
}

/** Index DOM boundaries against the serialized draft, including invisible paths. */
function indexMentionDom(root: Node) {
  const positions = new Map<Node, NodePosition>()
  const parts: string[] = []
  let length = 0
  function append(text: string) { parts.push(text); length += text.length }
  function walk(node: Node) {
    const start = length
    if (node.nodeType === Node.TEXT_NODE) append(node.textContent || '')
    else if (node instanceof HTMLElement && node.hasAttribute(referenceAttribute)) append(node.getAttribute(referenceAttribute)!)
    else if (node instanceof HTMLBRElement) append('\n')
    else {
      const boundaries = [length]
      const children = [...node.childNodes]
      children.forEach((child, index) => {
        if (block(child) && index > 0) append('\n')
        // The final BR is a browser caret filler. A real trailing break has a
        // second BR/empty block after it. Examine the live tree, not a range clone.
        if (child instanceof HTMLBRElement && index === children.length - 1) {
          positions.set(child, { start: length, end: length })
        } else walk(child)
        boundaries.push(length)
      })
      positions.set(node, { start, end: length, boundaries })
      return
    }
    positions.set(node, { start, end: length })
  }
  walk(root)
  return { text: parts.join(''), positions }
}

/** Only explicit file tokens have a hidden value; all other DOM is plain text. */
export function readMentionDom(node: Node): string {
  return indexMentionDom(node).text
}

export function mentionFragment(text: string, href: (path: string) => string): DocumentFragment {
  const fragment = document.createDocumentFragment()
  for (const part of fileMentionParts(text)) {
    if (!part.path) { fragment.append(document.createTextNode(part.text)); continue }
    const link = document.createElement('a')
    link.className = 'composer-file-mention'
    link.setAttribute(referenceAttribute, part.text)
    link.setAttribute('data-file-path', part.path)
    link.contentEditable = 'false'
    link.draggable = false
    link.tabIndex = -1
    link.href = href(part.path)
    link.title = part.path
    const label = document.createElement('span')
    label.textContent = part.name!
    link.append(label)
    fragment.append(link)
  }
  return fragment
}

export function mentionSelection(root: HTMLElement): { start: number; end: number } {
  const indexed = indexMentionDom(root)
  const selection = root.ownerDocument.getSelection()
  if (!selection?.rangeCount) return { start: indexed.text.length, end: indexed.text.length }
  const selected = selection.getRangeAt(0)
  if (!root.contains(selected.startContainer) || !root.contains(selected.endContainer)) {
    const end = indexed.text.length
    return { start: end, end }
  }
  function offset(container: Node, position: number, end: boolean) {
    const item = indexed.positions.get(container)
    if (item) {
      if (container.nodeType === Node.TEXT_NODE) return item.start + position
      return item.boundaries?.[position] ?? (position ? item.end : item.start)
    }
    // A mouse selection touching the label still copies/cuts the entire token.
    const token = container.parentElement?.closest(`[${referenceAttribute}]`)
    const tokenPosition = token && indexed.positions.get(token)
    if (!tokenPosition) throw new Error('The editor selection is outside its text model.')
    return end ? tokenPosition.end : tokenPosition.start
  }
  return { start: offset(selected.startContainer, selected.startOffset, false), end: offset(selected.endContainer, selected.endOffset, true) }
}

/** A reference is one editing unit: a caret can only sit before or after it. */
export function setMentionSelection(root: HTMLElement, start: number, end: number) {
  type Point = { node: Node; offset: number }
  function point(position: number): Point {
    let remaining = Math.max(0, position)
    function walk(node: Node): Point | null {
      if (node.nodeType === Node.TEXT_NODE) {
        if (remaining <= (node.textContent?.length || 0)) return { node, offset: remaining }
        remaining -= node.textContent?.length || 0
        return null
      }
      if (node instanceof HTMLElement && node.hasAttribute(referenceAttribute)) {
        const length = readMentionDom(node).length
        if (remaining <= length) {
          const index = [...node.parentNode!.childNodes].indexOf(node as ChildNode)
          return { node: node.parentNode!, offset: index + (remaining > length / 2 ? 1 : 0) }
        }
        remaining -= length
        return null
      }
      if (node instanceof HTMLBRElement) {
        if (node.nextSibling && remaining > 0) remaining--
        return null
      }
      if (remaining === 0) return { node, offset: 0 }
      for (const [index, child] of [...node.childNodes].entries()) {
        if (index > 0 && block(child)) {
          if (remaining === 0) return { node, offset: index }
          remaining--
        }
        const found = walk(child)
        if (found) return found
      }
      return null
    }
    return walk(root) || { node: root, offset: root.childNodes.length }
  }
  const from = point(start), to = point(end)
  const range = root.ownerDocument.createRange()
  range.setStart(from.node, from.offset)
  range.setEnd(to.node, to.offset)
  const selection = root.ownerDocument.getSelection()
  selection?.removeAllRanges()
  selection?.addRange(range)
}

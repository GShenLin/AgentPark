/** Window-level shortcuts must defer to focused editors and modal dialogs. */
export function canHandleWorkspaceClipboard(event: ClipboardEvent): boolean {
  if (event.defaultPrevented) return false
  const target = event.target instanceof Element ? event.target : null
  if (target?.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return false
  return !document.querySelector('[role="dialog"][aria-modal="true"]')
}

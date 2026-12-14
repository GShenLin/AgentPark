/** Retain real row heights while the browser skips offscreen history content. */
export function createDeferredHistoryRendering() {
  let root: HTMLElement | null = null
  let observer: ResizeObserver | undefined
  let width = 0
  const rows = new Set<HTMLElement>()

  function retainSize(row: HTMLElement, height: number) {
    if (!Number.isFinite(height) || height <= 0) return
    const value = `${height}px`
    if (row.style.getPropertyValue('--history-block-size') !== value) {
      row.style.setProperty('--history-block-size', value)
    }
    row.dataset.historyMeasured = ''
  }

  function measure(items: HTMLElement[]) {
    // Read all sizes before changing any styles; this runs when history or its
    // width changes, never for composer text edits. No guessed row heights.
    const measurements = items.map(row => {
      const style = getComputedStyle(row)
      const insets = [style.paddingTop, style.paddingBottom, style.borderTopWidth, style.borderBottomWidth]
        .reduce((total, value) => total + (Number.parseFloat(value) || 0), 0)
      // Computed sizes stay in layout pixels, including inside scaled windows.
      const height = Number.parseFloat(style.height) - (style.boxSizing === 'border-box' ? insets : 0)
      return { row, height }
    })
    for (const { row, height } of measurements) retainSize(row, height)
  }

  function dispose() {
    observer?.disconnect()
    for (const row of rows) {
      delete row.dataset.historyMeasured
      row.style.removeProperty('--history-block-size')
    }
    rows.clear()
    root = null
    observer = undefined
  }

  function prepare(container: HTMLElement) {
    if (typeof ResizeObserver === 'undefined' || typeof CSS === 'undefined'
      || !CSS.supports('content-visibility', 'auto')) return
    if (root !== container) {
      dispose()
      root = container
      width = container.clientWidth
      observer = new ResizeObserver(entries => {
        if (root && root.clientWidth !== width) {
          width = root.clientWidth
          // Sidebar/window resizing invalidates the retained wrapped-text sizes.
          for (const row of rows) delete row.dataset.historyMeasured
          measure([...rows])
          return
        }
        for (const entry of entries) {
          const row = entry.target as HTMLElement
          if (rows.has(row)) retainSize(row, entry.contentRect.height)
        }
      })
      observer.observe(container)
    }
    const children = new Set(Array.from(container.children).filter((child): child is HTMLElement =>
      child instanceof HTMLElement && (child.classList.contains('turn-group') || child.classList.contains('feed-item'))))
    for (const row of rows) {
      if (!children.has(row)) { observer!.unobserve(row); rows.delete(row) }
    }
    const added = [...children].filter(row => !rows.has(row))
    measure(added)
    for (const row of added) { rows.add(row); observer!.observe(row) }
  }

  return { prepare, dispose }
}

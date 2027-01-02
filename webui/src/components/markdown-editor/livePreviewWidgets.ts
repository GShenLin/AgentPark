import { WidgetType, type EditorView } from '@codemirror/view'
import katex from 'katex'
import { t } from '../../i18n'
import { renderMarkdownText, resolveMarkdownImageHref, rewriteHtmlMediaUrls, type MarkdownFileContext } from '../memoryMarkdown'

export class BulletWidget extends WidgetType {
  eq(): boolean {
    return true
  }

  toDOM(): HTMLElement {
    const span = document.createElement('span')
    span.className = 'cm-md-bullet'
    span.setAttribute('aria-hidden', 'true')
    return span
  }
}

export class TaskCheckboxWidget extends WidgetType {
  readonly checked: boolean
  readonly markerFrom: number
  readonly markerTo: number

  constructor(checked: boolean, markerFrom: number, markerTo: number) {
    super()
    this.checked = checked
    this.markerFrom = markerFrom
    this.markerTo = markerTo
  }

  eq(other: TaskCheckboxWidget): boolean {
    return this.checked === other.checked
      && this.markerFrom === other.markerFrom
      && this.markerTo === other.markerTo
  }

  toDOM(view: EditorView): HTMLElement {
    const wrap = document.createElement('span')
    wrap.className = 'cm-md-task-wrap'
    const input = document.createElement('input')
    input.type = 'checkbox'
    input.className = 'cm-md-task-checkbox'
    input.checked = this.checked
    input.setAttribute('aria-label', this.checked ? 'Completed task' : 'Incomplete task')
    input.addEventListener('mousedown', event => {
      event.preventDefault()
    })
    input.addEventListener('click', event => {
      event.stopPropagation()
      const current = view.state.doc.sliceString(this.markerFrom, this.markerTo)
      if (!/^\[[ xX]\]$/.test(current)) return
      const replacement = current === '[ ]' ? '[x]' : '[ ]'
      view.dispatch({
        changes: { from: this.markerFrom, to: this.markerTo, insert: replacement },
      })
    })
    wrap.appendChild(input)
    return wrap
  }

  ignoreEvent(): boolean {
    return true
  }
}

export class HorizontalRuleWidget extends WidgetType {
  eq(): boolean {
    return true
  }

  toDOM(): HTMLElement {
    const hr = document.createElement('div')
    hr.className = 'cm-md-hr'
    hr.setAttribute('role', 'separator')
    return hr
  }
}

export class CodeFenceBadgeWidget extends WidgetType {
  readonly language: string

  constructor(language: string) {
    super()
    this.language = language
  }

  eq(other: CodeFenceBadgeWidget): boolean {
    return this.language === other.language
  }

  toDOM(): HTMLElement {
    const badge = document.createElement('span')
    badge.className = 'cm-md-code-lang'
    badge.textContent = this.language || 'code'
    return badge
  }
}

export class MathWidget extends WidgetType {
  readonly source: string
  readonly displayMode: boolean
  readonly blockFrom: number

  constructor(source: string, displayMode: boolean, blockFrom: number) {
    super()
    this.source = source
    this.displayMode = displayMode
    this.blockFrom = blockFrom
  }

  eq(other: MathWidget): boolean {
    return this.source === other.source
      && this.displayMode === other.displayMode
      && this.blockFrom === other.blockFrom
  }

  toDOM(view: EditorView): HTMLElement {
    const el = document.createElement(this.displayMode ? 'div' : 'span')
    el.className = this.displayMode ? 'cm-md-math-block' : 'cm-md-math-inline'
    el.innerHTML = katex.renderToString(this.source, {
      displayMode: this.displayMode,
      throwOnError: false,
    })
    if (this.displayMode) {
      el.addEventListener('mousedown', event => {
        event.preventDefault()
        view.dispatch({ selection: { anchor: this.blockFrom } })
        view.focus()
      })
    }
    return el
  }

  ignoreEvent(): boolean {
    return this.displayMode
  }
}

export class ImagePreviewWidget extends WidgetType {
  readonly rawSrc: string
  readonly alt: string
  readonly title: string
  readonly inlinePreview: boolean
  readonly context: MarkdownFileContext
  readonly nodeFrom: number

  constructor(
    rawSrc: string,
    alt: string,
    title: string,
    inlinePreview: boolean,
    context: MarkdownFileContext,
    nodeFrom: number,
  ) {
    super()
    this.rawSrc = rawSrc
    this.alt = alt
    this.title = title
    this.inlinePreview = inlinePreview
    this.context = context
    this.nodeFrom = nodeFrom
  }

  eq(other: ImagePreviewWidget): boolean {
    return this.rawSrc === other.rawSrc
      && this.alt === other.alt
      && this.title === other.title
      && this.inlinePreview === other.inlinePreview
      && this.context.documentPath === other.context.documentPath
      && this.nodeFrom === other.nodeFrom
  }

  toDOM(view: EditorView): HTMLElement {
    const wrapper = document.createElement(this.inlinePreview ? 'span' : 'div')
    wrapper.className = this.inlinePreview ? 'cm-md-image-inline' : 'cm-md-image-block'
    const img = document.createElement('img')
    img.src = resolveMarkdownImageHref(this.rawSrc, this.context)
    img.alt = this.alt
    if (this.title) img.title = this.title
    img.className = 'cm-md-image'
    img.loading = 'lazy'
    img.dataset.mdImageSrc = img.src
    img.dataset.mdImageAlt = this.alt
    wrapper.appendChild(img)

    if (this.inlinePreview) {
      wrapper.addEventListener('click', event => {
        const mouse = event as MouseEvent
        if (mouse.ctrlKey || mouse.metaKey) return
        view.dispatch({ selection: { anchor: this.nodeFrom } })
        view.focus()
      })
    }
    return wrapper
  }
}

export class RenderedBlockWidget extends WidgetType {
  readonly rawMarkdown: string
  readonly kind: 'table' | 'html'
  readonly context: MarkdownFileContext
  readonly blockFrom: number

  constructor(rawMarkdown: string, kind: 'table' | 'html', context: MarkdownFileContext, blockFrom: number) {
    super()
    this.rawMarkdown = rawMarkdown
    this.kind = kind
    this.context = context
    this.blockFrom = blockFrom
  }

  eq(other: RenderedBlockWidget): boolean {
    return this.rawMarkdown === other.rawMarkdown
      && this.kind === other.kind
      && this.context.documentPath === other.context.documentPath
      && this.blockFrom === other.blockFrom
  }

  toDOM(view: EditorView): HTMLElement {
    const container = document.createElement('div')
    container.className = this.kind === 'table' ? 'cm-md-table-widget' : 'cm-md-html-widget'
    container.title = t(this.kind === 'table' ? 'memory.file.tableEditHint' : 'memory.file.htmlBlockEditHint')
    container.innerHTML = this.kind === 'table'
      ? renderMarkdownText(this.rawMarkdown, this.context)
      : rewriteHtmlMediaUrls(this.rawMarkdown, this.context)

    container.addEventListener('mousedown', event => {
      const target = event.target as HTMLElement | null
      const anchor = target?.closest('a')
      if (anchor && (event.ctrlKey || event.metaKey)) return
      event.preventDefault()
      view.dispatch({ selection: { anchor: this.blockFrom } })
      view.focus()
    })
    return container
  }

  ignoreEvent(event: Event): boolean {
    if (event.type === 'click') {
      const target = event.target as HTMLElement | null
      if (target?.closest('a') || target?.closest('img')) return false
    }
    return true
  }
}

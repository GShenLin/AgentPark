import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createRenderer, defineComponent, h, nextTick, watch } from 'vue'
import Panel from '../src/components/settings/KnowledgeSettingsPanel.vue'
import { setLocale } from '../src/i18n'
import { deleteKnowledge, emptyKnowledgeConfig, listKnowledge, listKnowledgeDocuments, renameKnowledge, searchKnowledge, type KnowledgeLibrary } from '../src/knowledgeApi'

vi.mock('../src/knowledgeApi', async importOriginal => ({
  ...await importOriginal<typeof import('../src/knowledgeApi')>(), listKnowledge: vi.fn(), renameKnowledge: vi.fn(),
  deleteKnowledge: vi.fn(), listKnowledgeDocuments: vi.fn(), searchKnowledge: vi.fn(),
}))
const loadForm = vi.hoisted(() => vi.fn())
vi.mock('../src/components/settings/KnowledgeLibraryForm.vue', () => ({ default: defineComponent({
  props: { library: Object }, emits: ['cancel'],
  setup(props, { emit }) {
    watch(() => props.library, value => loadForm(value?.id), { immediate: true })
    return () => h('config-editor', { libraryId: props.library?.id, onCancel: () => emit('cancel') })
  },
}) }))
vi.mock('../src/components/settings/KnowledgeApplicationSources.vue', () => ({ default: { render: () => null } }))
vi.mock('../src/components/KnowledgeSourceDialog.vue', () => ({ default: { render: () => null } }))

type Host = { tag: string; text: string; props: Record<string, unknown>; children: Host[]; parent?: Host }
const node = (tag: string, text = ''): Host => ({ tag, text, props: {}, children: [] })
const renderer = createRenderer<Host, Host>({
  createElement: tag => node(tag), createText: text => node('text', text), createComment: () => node('comment'),
  setText: (el, text) => { el.text = text }, setElementText: (el, text) => { el.text = text; el.children = [] },
  patchProp: (el, key, _previous, next) => { el.props[key] = next },
  insert(child, parent, anchor) {
    if (child.parent) child.parent.children.splice(child.parent.children.indexOf(child), 1)
    const index = anchor ? parent.children.indexOf(anchor) : -1
    parent.children.splice(index < 0 ? parent.children.length : index, 0, child)
    child.parent = parent
  },
  remove(child) {
    child.parent?.children.splice(child.parent.children.indexOf(child), 1)
    child.parent = undefined
  },
  parentNode: el => el.parent ?? null,
  nextSibling: el => el.parent?.children[el.parent.children.indexOf(el) + 1] ?? null,
})
const walk = (el: Host): Host[] => [el, ...el.children.flatMap(walk)]
const content = (el: Host): string => el.text + el.children.map(content).join('')
const find = (el: Host, tag: string) => walk(el).find(child => child.tag === tag)
function click(el: Host, label: string) {
  const button = walk(el).find(child => child.tag === 'button' && content(child) === label)!
  expect(button.props.disabled).toBe(false)
  ;(button.props.onClick as (event: Event) => void)(new Event('click'))
}
const library = (id: string, status = 'empty'): KnowledgeLibrary => ({
  ...emptyKnowledgeConfig(), source_mode: 'application', embedding_url: '', index_configured: false,
  id, name: 'Team / Agent', has_api_key: false,
  progress: { status, phase: 'idle', discovered: 0, excluded: 0, current_path: '', error: '', documents: {}, chunks: {}, index_bytes: 0 },
})
let app: ReturnType<typeof renderer.createApp>
let root: Host
const cards = () => walk(root).filter(el => el.tag === 'article' && el.props.class === 'knowledge-card')

beforeEach(async () => {
  setLocale('zh-CN')
  vi.resetAllMocks()
  vi.useFakeTimers()
  vi.mocked(listKnowledge).mockImplementation(async () => ({
    libraries: [{ ...library('first'), node_note: '招式资料\n与状态树' }, library('second'), library('third', 'running')], worker_error: '',
  }))
  root = node('root')
  app = renderer.createApp(Panel)
  app.mount(root)
  await nextTick()
  await nextTick()
})

afterEach(() => {
  app.unmount()
  setLocale('en-US')
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

it('updates shared settings copy when the display language changes', async () => {
  expect(content(cards()[0])).toContain('配置')
  setLocale('en-US')
  await nextTick()
  expect(content(cards()[0])).toContain('Configure')
  expect(content(cards()[0])).toContain('Source: Saved material')
})

it('opens config under only the selected card and keeps the form loaded through polling', async () => {
  const [first, second] = cards() as [Host, Host]
  expect(content(first)).toContain('智能体备注：招式资料\n与状态树')
  expect(content(second)).not.toContain('智能体备注')
  click(second, '配置')
  await nextTick()
  expect(find(first, 'config-editor')).toBeUndefined()
  expect(find(second, 'config-editor')?.props.libraryId).toBe('second')
  await vi.advanceTimersByTimeAsync(3000)
  expect(loadForm).toHaveBeenCalledExactlyOnceWith('second')
  click(first, '配置')
  await nextTick()
  expect(find(second, 'config-editor')).toBeUndefined()
  expect(find(first, 'config-editor')?.props.libraryId).toBe('first')
  click(first, '配置')
  await nextTick()
  expect(find(root, 'config-editor')).toBeUndefined()
  click(root, '添加文件夹知识库')
  await nextTick()
  expect(find(root, 'config-editor')).toBeDefined()
  expect(cards().every(card => !find(card, 'config-editor'))).toBe(true)
})

it('renames the requested card without opening the index settings', async () => {
  vi.mocked(renameKnowledge).mockResolvedValue({ name: '状态树' })
  const [first, second, third] = cards() as [Host, Host, Host]
  click(third, '重命名')
  await nextTick()
  expect(find(third, 'form')).toBeDefined()
  click(first, '重命名')
  await nextTick()
  expect(find(third, 'form')).toBeUndefined()
  expect(find(second, 'form')).toBeUndefined()
  const input = find(first, 'input')!
  expect(input.props.value).toBe('Team / Agent')
  ;(input.props.onInput as (event: { target: { value: string } }) => void)({ target: { value: ' 状态树 ' } })
  await nextTick()
  ;(find(first, 'form')!.props.onSubmit as (event: Event) => void)(new Event('submit'))
  await nextTick()
  await nextTick()
  expect(renameKnowledge).toHaveBeenCalledExactlyOnceWith('first', '状态树')
  expect(find(first, 'strong')?.text).toBe('状态树')
  expect(find(second, 'strong')?.text).toBe('Team / Agent')
  expect(find(first, 'form')).toBeUndefined()
  expect(find(root, 'config-editor')).toBeUndefined()
})

it('confirms deletion, disables it for active libraries, and ignores a stale poll response', async () => {
  const confirm = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true)
  vi.stubGlobal('window', { confirm })
  vi.mocked(deleteKnowledge).mockResolvedValue({ ok: true })
  const [first, second, running] = cards() as [Host, Host, Host]
  expect(walk(running).find(el => el.tag === 'button' && content(el) === '删除知识库')?.props.disabled).toBe(true)
  click(first, '删除知识库')
  expect(confirm).toHaveBeenCalledWith(expect.stringContaining('原始文件和聊天记录不会被删除'))
  expect(deleteKnowledge).not.toHaveBeenCalled()
  click(first, '配置')
  await nextTick()
  let respond!: (result: Awaited<ReturnType<typeof listKnowledge>>) => void
  vi.mocked(listKnowledge).mockReturnValueOnce(new Promise(resolve => { respond = resolve }))
  await vi.advanceTimersByTimeAsync(3000)
  click(first, '删除知识库')
  await vi.advanceTimersByTimeAsync(0)
  respond({ libraries: [library('first'), library('second'), library('third', 'running')], worker_error: '' })
  await vi.advanceTimersByTimeAsync(0)
  expect(deleteKnowledge).toHaveBeenCalledExactlyOnceWith('first')
  expect(cards()).toEqual([second, running])
  expect(content(root)).toContain('已删除')
  expect(find(root, 'config-editor')).toBeUndefined()
})

it('shows failed deletion and lets the user retry an interrupted cleanup', async () => {
  vi.stubGlobal('window', { confirm: vi.fn().mockReturnValue(true) })
  vi.mocked(deleteKnowledge).mockRejectedValueOnce(new Error('索引文件被占用')).mockResolvedValueOnce({ ok: true })
  click(cards()[0]!, '删除知识库')
  await vi.advanceTimersByTimeAsync(0)
  expect(content(root)).toContain('索引文件被占用')
  expect(cards()).toHaveLength(3)
  vi.mocked(listKnowledge).mockResolvedValueOnce({ libraries: [library('first', 'deleting')], worker_error: '' })
  await vi.advanceTimersByTimeAsync(3000)
  expect(content(cards()[0]!)).toContain('待完成删除')
  click(cards()[0]!, '重试删除')
  await vi.advanceTimersByTimeAsync(0)
  expect(cards()).toHaveLength(0)
})

it('shows searchable document counts without a directory scan count for application libraries', async () => {
  const application = library('application', 'completed')
  const directory = library('directory', 'completed')
  vi.mocked(listKnowledge).mockResolvedValue({ libraries: [
    { ...application, progress: { ...application.progress, documents: { ready: 2 } } },
    { ...directory, source_mode: 'directory', index_configured: true,
      progress: { ...directory.progress, discovered: 3, documents: { ready: 5 } } },
  ], worker_error: '' })
  await vi.advanceTimersByTimeAsync(3000)
  const [applicationCard, directoryCard] = cards() as [Host, Host]
  expect(content(applicationCard)).toContain('可检索文档 2 份')
  expect(content(applicationCard)).not.toContain('目录扫描发现')
  expect(content(directoryCard)).toContain('本次目录扫描发现 3 文件')
  expect(content(directoryCard)).toContain('可检索文档 5 份')
})

it('expands documents inside the requested card and closes the previous panel when switching', async () => {
  vi.mocked(listKnowledgeDocuments).mockResolvedValueOnce({
    items: [{ id: 1, path: 'first-only.md', state: 'ready', chunk_count: 1, error: '', warning: '' }], next_cursor: 1,
  }).mockResolvedValueOnce({ items: [], next_cursor: null })
  const [first, second, third] = cards() as [Host, Host, Host]
  const expanded = (card: Host) => walk(card).find(child => child.props.class === 'knowledge-inspect')
  const toggle = (card: Host) => walk(card).find(child => child.tag === 'button' && content(child) === '文档与检索测试')

  click(first, '文档与检索测试')
  await vi.advanceTimersByTimeAsync(0)
  expect(content(expanded(first)!)).toContain('first-only.md')
  expect(toggle(first)?.props['aria-expanded']).toBe(true)
  expect(expanded(second)).toBeUndefined()

  click(second, '文档与检索测试')
  await vi.advanceTimersByTimeAsync(0)
  expect(expanded(first)).toBeUndefined()
  expect(expanded(second)).toBeDefined()
  expect(content(expanded(second)!)).not.toContain('first-only.md')
  expect(expanded(third)).toBeUndefined()
  expect(toggle(first)?.props['aria-expanded']).toBe(false)
  expect(toggle(second)?.props['aria-expanded']).toBe(true)

  click(second, '文档与检索测试')
  await nextTick()
  expect(cards().every(card => !expanded(card))).toBe(true)
  expect(toggle(second)?.props['aria-expanded']).toBe(false)
  expect(vi.mocked(listKnowledgeDocuments).mock.calls).toEqual([['first', 0, ''], ['second', 0, '']])
})

it('defaults to keywords only without configured Embedding and surfaces configured model errors', async () => {
  vi.mocked(listKnowledgeDocuments).mockResolvedValue({ items: [], next_cursor: null })
  vi.mocked(searchKnowledge)
    .mockResolvedValueOnce({ query: 'cats', mode: 'keyword', matches: [], partial: false, index_status: 'completed', coverage: {} })
    .mockRejectedValueOnce(new Error('Embedding 模型不可用'))
  vi.mocked(listKnowledge).mockResolvedValue({ libraries: [
    library('keyword', 'completed'), { ...library('configured', 'completed'), index_configured: true },
  ], worker_error: '' })
  await vi.advanceTimersByTimeAsync(3000)
  const [keyword, configured] = cards() as [Host, Host]
  const control = (label: string) => walk(root).find(child => child.props['aria-label'] === label)!
  const form = () => walk(root).find(el => el.tag === 'form' && walk(el).includes(control('知识库查询')))!

  click(keyword, '文档与检索测试')
  await vi.advanceTimersByTimeAsync(0)
  const select = control('检索方式')
  expect(select.props.value).toBe('keyword')
  expect(select.children.find(option => option.props.value === 'hybrid')?.props.disabled).toBe(true)
  expect(select.children.find(option => option.props.value === 'semantic')?.props.disabled).toBe(true)
  expect(content(root)).toContain('语义和混合检索需要配置向量模型')
  ;(control('知识库查询').props.onInput as (event: { target: { value: string } }) => void)({ target: { value: 'cats' } })
  ;(form().props.onSubmit as (event: Event) => void)(new Event('submit'))
  await vi.advanceTimersByTimeAsync(0)
  expect(searchKnowledge).toHaveBeenNthCalledWith(1, 'keyword', 'cats', 'keyword')

  click(configured, '文档与检索测试')
  await vi.advanceTimersByTimeAsync(0)
  expect(control('检索方式').props.value).toBe('hybrid')
  ;(form().props.onSubmit as (event: Event) => void)(new Event('submit'))
  await vi.advanceTimersByTimeAsync(0)
  expect(searchKnowledge).toHaveBeenNthCalledWith(2, 'configured', 'cats', 'hybrid')
  expect(searchKnowledge).toHaveBeenCalledTimes(2)
  expect(content(configured)).toContain('Embedding 模型不可用')
  expect(content(keyword)).not.toContain('Embedding 模型不可用')
})

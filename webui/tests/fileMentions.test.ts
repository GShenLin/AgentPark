import { describe, expect, it } from 'vitest'
import { marked } from 'marked'
import { fileMentionParts, fileMentionText, mentionAt } from '../src/fileMentions'

describe('workspace file mentions', () => {
  it('restores inline file labels while retaining every character of the serialized draft', () => {
    const paths = ['E:\\My Project\\中文.txt', '/root/my `draft`.md', '/work/````.txt']
    const text = '查看 ' + paths.map(fileMentionText).join('然后 ') + '谢谢'
    const parts = fileMentionParts(text)
    expect(parts.map(part => part.text).join('')).toBe(text)
    expect(parts.filter(part => part.path).map(part => part.path)).toEqual(paths)
    expect(parts.filter(part => part.path).map(part => part.name)).toEqual(['中文.txt', 'my `draft`.md', '````.txt'])
    expect(fileMentionParts('@` relative/path `')).toEqual([{ text: '@` relative/path `' }])
  })
  it('accepts nested paths, Windows separators and non-ASCII filenames', () => {
    for (const text of ['@src/main.ts', '@src\\main.ts', '请看＠文档/报告.md']) {
      expect(mentionAt(text, text.length)?.query).toBe(text.slice(text.lastIndexOf('@') >= 0 ? text.lastIndexOf('@') + 1 : text.indexOf('＠') + 1))
    }
    expect(mentionAt('a@b.com', 7)).toBeNull()
    expect(mentionAt('`file` ', 7)).toBeNull()
  })

  it('inserts a literal absolute reference with spaces and backticks into the sent text', () => {
    for (const path of ['E:\\My Project\\中文.txt', '/root/my `draft`.md', '/work/````.txt']) {
      const text = fileMentionText(path)
      const tokens = marked.lexer(text)
      const inline = tokens[0] && 'tokens' in tokens[0] ? tokens[0].tokens : []
      expect(inline?.find(token => token.type === 'codespan')?.text).toBe(path)
      expect(mentionAt(text, text.length)).toBeNull()
    }
  })
})

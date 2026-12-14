import { afterEach, describe, expect, it } from 'vitest'
import { createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import defaultTheme from '../../theme/default/theme.json'
import ThemeSettingsForm from '../src/components/settings/ThemeSettingsForm.vue'
import { localeDefinitions, setLocale } from '../src/i18n'

const presets = ['noir-gold', 'default', 'my-theme'].map(id => ({ id, path: `theme/${id}/theme.json` }))

afterEach(() => setLocale('en-US'))

async function renderThemeSettings(props: { data: Record<string, unknown>; activePresetId: string }) {
  const html = await renderToString(createSSRApp(ThemeSettingsForm, { ...props, presets }))
  return html.replace(/ data-v-[a-f0-9]+(?=[ >])/g, '').replace(/<!--\[?\]?-->/g, '')
}

describe('theme settings localization', () => {
  it('provides labels for every panel, group and field in the Classic theme', () => {
    for (const { code, messages } of localeDefinitions) {
      for (const [panel, groups] of Object.entries(defaultTheme.panels)) {
        expect(messages[`themeSettings.panel.${panel}`], `${code}: ${panel}`).toBeTruthy()
        for (const [group, fields] of Object.entries(groups)) {
          expect(messages[`themeSettings.group.${group}`], `${code}: ${panel}.${group}`).toBeTruthy()
          for (const field of Object.keys(fields)) {
            const label = messages[`themeSettings.field.${group}.${field}`] ?? messages[`themeSettings.field.${field}`]
            expect(label, `${code}: ${panel}.${group}.${field}`).toBeTruthy()
          }
        }
      }
    }
  })

  it('renders localized panel controls and options without changing their underlying values', async () => {
    const props = {
      data: { panels: { memoryPanel: defaultTheme.panels.memoryPanel } },
      activePresetId: 'noir-gold',
    }

    setLocale('zh-CN')
    const zh = await renderThemeSettings(props)
    expect(zh).toContain('当前预设：曜石黑金（noir-gold）')
    expect(zh).toContain('value="default">经典模式（default）</option>')
    expect(zh.indexOf('<option value="default"')).toBeLessThan(zh.indexOf('<option value="noir-gold"'))
    expect(zh).toContain('value="my-theme">my-theme</option>')
    expect(zh).toContain('value="memoryPanel">记忆面板</option>')
    expect(zh).toContain('<h4>背景</h4>')
    expect(zh).toContain('图片缩放')
    expect(zh).toContain('value="cover">铺满区域（可能裁切）</option>')
    expect(zh).toMatch(/<option value(?:="")?>未设置<\/option>/)
    expect(zh).toContain('value="repeat-x">水平平铺</option>')
    expect(zh).toContain('value="multiply">正片叠底</option>')
    expect(zh).toContain('正文字号')
    expect(zh).toContain('aria-label="调色板"')
    expect(zh).toContain('title="透明"')
    expect(zh).toContain('aria-label="不透明度：颜色"')
    expect(zh).toContain('>浏览</button>')
    expect(zh).not.toContain('themeSettings.')

    setLocale('en-US')
    const en = await renderThemeSettings(props)
    expect(en).toContain('Active preset: Obsidian Gold (noir-gold)')
    expect(en).toContain('value="default">Classic (default)</option>')
    expect(en).toContain('value="memoryPanel">Memory panel</option>')
    expect(en).toContain('value="cover">Fill area (may crop)</option>')
    expect(en).toContain('Body text size')
  })

  it('preserves custom preset and theme identifiers when no translation exists', async () => {
    setLocale('zh-CN')
    const html = await renderThemeSettings({
      data: { panels: { customPanel: { customGroup: { customField: '1rem' } } } },
      activePresetId: 'my-theme',
    })

    expect(html).toContain('当前预设：my-theme')
    expect(html).toContain('<h3>customPanel</h3>')
    expect(html).toContain('<h4>customGroup</h4>')
    expect(html).toContain('<span>customField</span>')
    expect(html).toContain('value="1rem"')
  })
})

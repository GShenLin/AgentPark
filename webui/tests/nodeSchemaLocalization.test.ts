import { afterEach, describe, expect, it } from 'vitest'
import { computed } from 'vue'
import { setLocale } from '../src/i18n'
import { getSchemaFieldHint, getSchemaFieldLabel, getSchemaFieldOptions, getSchemaInputAttrs } from '../src/composables/nodeSchemaFields'
import { createNodeConfigFieldSections } from '../src/components/agent-board/nodeConfigFieldGroups'
import { voiceFieldOptions, voiceProviderHint } from '../src/voice/voiceSettingsFields'

afterEach(() => setLocale('en-US'))

describe('node schema localization', () => {
  it('updates the same cached schema and sections in both directions without changing values', () => {
    const schema = {
      instruction: { type: 'text', label: 'instruction' },
      working_path: { type: 'string', label: 'Working Path', placeholder: 'Select or enter the node working directory' },
      reasoning_effort: { type: 'select', label: 'reasoning_effort', provider_feature: { supported: true, values: ['high', 'max'] }, options: ['high', 'max'] },
      voice_model: { type: 'select', label: '语音模型' },
      image_max_images: { type: 'number', label: 'sequential_image_generation_options.max_images' },
    }
    const original = JSON.stringify(schema)
    const view = computed(() => ({
      label: getSchemaFieldLabel(schema, 'instruction'),
      hint: getSchemaFieldHint(schema, 'reasoning_effort'),
      placeholder: getSchemaInputAttrs(schema, 'working_path').placeholder,
      options: getSchemaFieldOptions(schema, 'reasoning_effort'),
      sections: createNodeConfigFieldSections('agent_node', Object.keys(schema), schema),
    }))
    setLocale('zh-CN')
    expect(view.value.label).toBe('指令')
    expect(view.value.hint).toContain('支持推理强度')
    expect(view.value.options).toEqual([{ value: 'high', label: '高' }, { value: 'max', label: '最高' }])
    expect(view.value.placeholder).toBe('选择或输入智能体工作目录')
    expect(view.value.sections.map(section => section.label)).toEqual(['通用', '语音设置'])
    expect(getSchemaFieldLabel(schema, 'image_max_images')).toBe('最大图片数量')
    setLocale('en-US')
    expect(view.value.label).toBe('Instructions')
    expect(view.value.sections.map(section => section.label)).toEqual(['Common', 'Voice settings'])
    expect(view.value.options.map(option => option.value)).toEqual(['high', 'max'])
    setLocale('zh-CN')
    expect(view.value.label).toBe('指令')
    expect(JSON.stringify(schema)).toBe(original)
  })

  it('preserves provider, model, capability, and user-authored names even when they match enum words', () => {
    setLocale('zh-CN')
    for (const key of ['provider_id', 'model', 'voice', 'voice_model', 'tools', 'skills', 'plugins', 'mcp_servers', 'knowledge_ids']) {
      expect(getSchemaFieldOptions({ [key]: { options: [{ value: 'high', label: 'high', description: 'My description' }] } }, key))
        .toEqual([{ value: 'high', label: 'high', description: 'My description' }])
    }
    expect(getSchemaFieldLabel({ custom: { label: 'My custom setting' } }, 'custom')).toBe('My custom setting')
    expect(getSchemaFieldHint({ custom: { description: 'External plugin prose' } }, 'custom')).toBe('External plugin prose')
  })

  it('renders parameterized backend descriptions and provider requirements with live locale changes', () => {
    const schema = {
      image_size: { description_i18n: { key: 'nodeUi.imageLimits', parameters: { family: 'Seedream', presets: '2K, 4K', min: 100, max: 400 } } },
      tools: { label: 'tools', provider_feature: { supported: false, requires: 'Responses API' } },
    }
    setLocale('zh-CN')
    expect(getSchemaFieldHint(schema, 'image_size')).toContain('像素数 100–400')
    expect(getSchemaFieldHint(schema, 'tools')).toContain('需要：Responses API')
    setLocale('en-US')
    expect(getSchemaFieldHint(schema, 'image_size')).toContain('100–400 pixels')
  })

  it('localizes dependent voice controls without replacing unavailable saved IDs', () => {
    const fields = { voice_provider_id: 'custom', voice_model: 'saved-model', voice: 'saved-voice' }
    const schema = { voice_provider_id: { catalogs: { custom: { delegation: true, models: [] } } } }
    setLocale('zh-CN')
    expect(voiceFieldOptions(schema, fields, 'voice')?.[0]).toEqual({ value: 'saved-voice', label: 'saved-voice（当前配置不可用，请重新选择）' })
    expect(voiceProviderHint(schema, fields)).toContain('委派')
    setLocale('en-US')
    expect(voiceFieldOptions(schema, fields, 'voice')?.[0]?.label).toContain('unavailable')
    expect(voiceProviderHint(schema, fields)).toContain('delegated')
    expect(fields.voice).toBe('saved-voice')
  })

  it('places completion_popup in common fields for agent_node, exposes it on acp_agent_node, and localizes options', () => {
    const schema = {
      acp_config: { type: 'json', label: 'ACP Agent' },
      working_path: { type: 'text', label: 'Working Path' },
      completion_popup: {
        type: 'select',
        label: 'Completion Popup',
        default: 'inherit',
        options: [
          { value: 'inherit', label: 'Follow global default' },
          { value: 'enabled', label: 'Always show popup' },
          { value: 'disabled', label: 'Do not show popup' },
        ],
        description: 'Whether to show completion popup notifications after this node persists output (desktop window, in-page card, and browser notification). Does not affect unread badges or completion sound.',
      },
    }
    setLocale('zh-CN')
    expect(getSchemaFieldLabel(schema, 'completion_popup')).toBe('落盘后弹出通知')
    expect(getSchemaFieldHint(schema, 'completion_popup')).toContain('不影响未读标记和完成提示音')
    expect(getSchemaFieldOptions(schema, 'completion_popup')).toEqual([
      { value: 'inherit', label: '跟随全局设置' },
      { value: 'enabled', label: '始终弹出通知' },
      { value: 'disabled', label: '不弹出通知' },
    ])
    expect(createNodeConfigFieldSections('agent_node', ['working_path', 'completion_popup'], schema)).toEqual([
      { id: 'common', label: '通用', collapsible: true, defaultOpen: false, keys: ['working_path', 'completion_popup'] },
    ])
    expect(createNodeConfigFieldSections('acp_agent_node', Object.keys(schema), schema)).toEqual([
      { id: 'fields', label: '', collapsible: false, defaultOpen: true, keys: ['acp_config', 'working_path', 'completion_popup'] },
    ])
  })
})

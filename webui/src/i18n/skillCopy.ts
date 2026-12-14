import { useI18n } from './index'
import type { SkillSource } from '../skillsApi'

import {
  skillCopyZh,
  skillResourceDescriptionZh as resourceDescriptionZh,
} from '../components/settings/skillCopyZh'

const titles: Readonly<Record<string, string>> = {
  'project/UISplite': '游戏界面素材拆分',
  'project/agently-mail': '邮件管理',
  'project/ark-doc-cli': '火山方舟文档',
  'project/browser-skill': '浏览器操作',
  'project/computer-use': '电脑操作',
  'project/cron': '定时任务',
  'project/cross-device-workflow': '跨设备工作',
  'project/dot-windows-cua-repair': 'Windows 桌面执行器修复',
  'project/find-skills': '查找技能',
  'project/grill-me': '方案逐轮问答',
  'project/grill-me-agentpark': '方案确认弹窗',
  'project/imagegen_gpt_official': 'Codex 图像生成与编辑',
  'project/knowledge': '知识库检索',
  'project/node-memory': '节点记忆',
  'project/openai-docs': 'OpenAI 开发者文档',
  'project/qwen-turbo-image-edit': '通义千问图像编辑',
  'project/ue-metahuman-offline-animation': 'MetaHuman 离线动画',
  'project/ue-video-body-mocap': 'MetaHuman 视频动捕',
  'project/user-interaction': '用户交互弹窗',
  'project/wechat-article': '微信公众号文章',
  'codex/create-statusline': 'Codex 终端状态栏',
  'codex/imagegen': '图像生成与编辑',
  'codex/openai-docs': 'Codex 使用与 API 入门',
  'codex/review-agent': '代码审查',
  'codex/skill-creator': '创建与更新技能',
  'codex/skill-installer': '安装技能',
}

const { locale } = useI18n()

export function localizedSkill(source: string | undefined, name: string, description: string) {
  const key = `${source}/${name}`
  const zh = locale.value === 'zh-CN'
  const localized = zh && (source === 'project' || source === 'codex')
    ? skillCopyZh(source, name)
    : undefined
  return {
    title: (zh ? titles[key] : undefined) ?? name,
    description: localized?.description ?? description,
    instructions: localized?.instructions,
  }
}

export function skillResourceDescriptionZh(source: SkillSource['kind'] | undefined, name: string, path: string): string | undefined {
  return locale.value === 'zh-CN' ? resourceDescriptionZh(source, name, path) : undefined
}

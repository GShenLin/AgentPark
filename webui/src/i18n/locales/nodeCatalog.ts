export const builtinNodesZh: Record<string, readonly [name: string, description: string]> = {
  agent_node: ['AI 智能体', '连接模型和工具，处理对话、图像、视频和音频任务。'],
  antigravity_node: ['Antigravity 命令行', '使用所选模型提供商或本机 Google 订阅登录运行 Antigravity。当前轮次执行期间收到的新输入会排队。'],
  gemini_cli_node: ['Gemini 命令行', '使用本机 Google 订阅登录或 AgentPark Gemini 模型提供商运行官方 Gemini CLI（@google/gemini-cli），支持连接 AgentPark Companion MCP。'],
  append_node: ['追加文本', '在输入文本前面或末尾添加固定内容。'],
  basic_trigger_node: ['手动触发器', '点击后手动触发下游流程。'],
  channel_receiver_node: ['频道接收器', '接收外部频道的消息并转发给下游智能体。'],
  channel_sender_node: ['频道发送器', '将上游智能体的输出发送到选定的外部频道。'],
  claude_node: ['Claude 智能体', '使用 AgentPark 中配置的模型提供商和模型运行 Claude。'],
  clock_node: ['间隔触发器', '按固定间隔向下游智能体发送设定的文本。'],
  codex_node: ['Codex 智能体', '使用 AgentPark 中配置的模型提供商和模型运行 Codex。'],
  console_command_node: ['执行命令', '执行命令行命令，实时显示标准输出和标准错误，并返回退出码。'],
  deepseek_harness_node: ['DeepSeek Harness 智能体', '使用所选模型提供商和模型运行 DeepSeek Harness，需要开发者权限。'],
  echo_node: ['回显输入', '原样输出收到的文本。'],
  event_node: ['事件分发', '根据事件键分发收到的输入。'],
  hermes_agent_node: ['Hermes 智能体', '使用所选模型提供商和模型运行 Hermes Agent，需要开发者权限。'],
  image_matting_node: ['图像抠图', '移除图像背景或使用 AI 抠图，输出经过校验的透明 PNG。'],
  input_output_test: ['输入输出测试', '测试多个输入和输出端口的路由。'],
  loop_node: ['循环执行', '按设定次数重复执行循环分支，完成后从退出分支继续。'],
  minimax_code_node: ['MiniMax Code 智能体', '使用所选模型提供商和模型运行 MiniMax Code，需要开发者权限。'],
  model_generation_node: ['三维模型生成', '使用 Hyper3D Rodin 生成可下载的三维模型。'],
  model_texture_generation_node: ['三维模型贴图', '根据参考图为已有三维模型生成贴图。'],
  multi_input_node: ['合并多路输入', '等待所有输入端口收到消息，再按端口顺序合并。'],
  openclaw_node: ['OpenClaw 智能体', '使用所选模型提供商和模型运行 OpenClaw，需要开发者权限。'],
  opencode_node: ['OpenCode 命令行', '使用所选模型提供商和模型运行 OpenCode。'],
  pi_node: ['Pi 智能体', '使用所选模型提供商和模型运行 Pi，需要开发者权限。'],
  response_node: ['固定回复', '输出预先设置的回复文本。'],
  save_file_node: ['保存文件', '将输入内容写入指定文件。'],
  timer_trigger_node: ['定时触发器', '到达设定的时间后输出文本。'],
  video_change_person_node: ['视频换人', '使用 Wan Animate Mix 将参考视频中的人物替换为指定人像。'],
}

const supportModes: Record<string, readonly [english: string, chinese: string]> = {
  general: ['General', '通用'],
  chat: ['Conversation', '对话'],
  image_generation: ['Image generation', '图像生成'],
  image_matting: ['Image matting', '图像抠图'],
  vision_understand: ['Image understanding', '图像理解'],
  video_generation: ['Video generation', '视频生成'],
  video_change_person: ['Video character replacement', '视频换人'],
  video_changeperson: ['Video character swap', '视频角色替换'],
  model_generation: ['Model generation', '模型生成'],
  '3d_model_generation': ['3D model generation', '三维建模'],
  rodin_generation: ['Rodin model generation', 'Rodin 建模'],
  model_texture_generation: ['Model texture generation', '模型贴图生成'],
  texture_generation: ['Texture generation', '贴图生成'],
  audio_generation: ['Audio generation', '音频生成'],
}

function supportModeMessages(index: 0 | 1) {
  return Object.fromEntries(Object.entries(supportModes).map(([id, labels]) => [`nodeCatalog.mode.${id}`, labels[index]]))
}

export const nodeCatalogEn = supportModeMessages(0)
export const nodeCatalogZh = supportModeMessages(1)
